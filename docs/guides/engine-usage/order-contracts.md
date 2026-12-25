# Order contracts and lifecycle

How a decision becomes orders: reversing a position, related multi-leg orders,
and the order lifecycle. Part of the [engine usage guide](../engine-usage.md).

## Contents

- [Reversing a position](#reversing-a-position)
- [Related multi-leg order contract](#related-multi-leg-order-contract)

## Reversing a position

A long becomes a short (or the reverse) in one decision with either type:

```python
# Order intents: close the whole position, then enter the other side.
return [
    OrderIntent(action="close", symbol="AAA"),
    OrderIntent(action="short", symbol="AAA", quantity=10.0),
]

# Weights: a target on the other side of the held position.
return PortfolioWeights(weights={"AAA": -0.5})
```

Both reduce, then add. A backtest or sim fills the close and the entry at the
same fill point; live sends the entry only after the close has filled.

- A decision holds one intent per symbol. The one exception is the pair above,
  in that order: a `close` with no quantity (or at least the held quantity),
  then a `long` or `short` opposite the held position, both ungrouped market
  orders whose `time_in_force` is not `day` or `gtc`. Anything else raises
  `ValueError` on the emitting bar.
- An entry that finds the close incomplete (volume-capped, below the venue
  minimum) is refused, so the position ends smaller, never larger, than asked.
  A rejected or partly filled entry leaves the position flat or partial.
- Live never sends an entry to open a position while the ledger still holds
  the symbol. A close that ends any way but filled (rejected, cancelled,
  expired, timed out, partly filled), for a grouped position too, halts the
  account and drops the entry; so does any halt before the entry is sent. A
  failed entry halts as any failed ungrouped order does. A restart before
  the entry is sent drops it, since it was decided before the restart, and so
  does a state store outage that holds it back until a newer bar has closed
  ([restart](live-operations.md#reconciliation-live-only)); the position
  ends flat once the close fills.
- An entry refused because the opposite position is still open, whether no
  close came before it or that close did not complete, is a `decision_skipped`
  event (reason `opposite_side`) and is logged once per symbol per run.

## Related multi-leg order contract

This section is the canonical `group_id` execution contract. Summaries in API,
architecture, and operational surfaces must preserve the mode boundary below;
`group_id` never upgrades serial broker requests into venue atomicity.

`OrderIntent.group_id` ties explicitly sized, related orders together for
synchronous research simulation. It covers spreads, rolls, inventory hedges,
and ordered cross-instrument exposure transitions without encoding
strategy-specific arbitrage types. Any number of independent groups — and
ungrouped intents (`group_id=None`) — can coexist in one decision, so multiple
concurrent arbitrage strategies each express their own group without blocking
each other or the rest of the decision.

Atomic multi-leg execution means the venue accepts the group as one
all-or-none transaction: every leg fills or none does. Separate API requests,
whether serial or concurrent, do not provide that guarantee; compensating
orders can add further exposure instead of restoring a portfolio. No adapter
currently exposes a venue-native combo order, so live execution submits each
leg of a group serially. If any leg in a group is rejected, cancelled, or
times out, the engine cancels that group's remaining legs and alerts —
unrelated groups and independent intents keep executing; it does not attempt
to unwind legs that already filled. Its unsent legs leave the queue in the
write that records the failed leg, so a restart never finds them queued
without it. A `PortfolioWeights` rebalance whose
grouped leg fails that way stops whole without halting, because replanning
it would send the same leg again. The strategy's decision on the next bar
replans from the current book: on the bar the failed leg was planned on the
strategy is not evaluated, so a leg goes out at most once per bar. A leg the
order poll sent ahead of any bar, such as one a failed write left queued,
went out on the next bar processed, which is held instead. The stop
holds in the process before it is written: its alert goes out, saying
`not recorded yet (<error>)` if the state store fails the write, and the
error then fails the cycle; the poll's retry of the bar neither replans nor
asks the strategy. The stop and its bar are checkpointed, so only a restart
before the store records them may send the leg once more.
If that symbol's leg ends unfilled again on the next target rebalance, with
no fill of the symbol between, the account halts instead, with the order's
alert saying the leg failed on the previous target rebalance too: a refusal
that repeats with nothing changed has a cause the engine cannot fix, and
replanning would send the leg on every bar. A fill of the symbol, a target
rebalance that completes, or a halt starts it over.
If a broker adds native combo support in
the future, use that adapter-specific capability instead. Before anything is
submitted, live planning preflights each group as a whole: a grouped `close`
for a symbol with no open position, or a grouped leg with no reference
price, fails its group and nothing in it is sent. The ungrouped form of
either is skipped as a no-op, exactly as in simulation — a close may
legitimately arrive after its position is already gone (an idempotent
close, or restart drift), and that must not halt the account.

Whether to close an already-filled leg after its sibling failed is a
strategy risk decision, not something the engine can decide generically —
the correct response depends on the strategy's hedge substitutability and
risk tolerance, which the engine has no visibility into. The engine does not
halt the account for a scoped group failure, so `on_bar` keeps being called
on the next completed bar as usual; the strategy sees the imbalance directly
through `ctx.positions` (the same information it used to assign `group_id`
in the first place) and can close the naked leg with an ordinary
`OrderIntent(action="close", ...)` through the normal decision path — no
separate recovery API is needed or provided.

```python
from librae import OrderIntent

return [
    OrderIntent(action="long", symbol="BTCUSDT", quantity=0.10, group_id="basis"),
    OrderIntent(action="short", symbol="BTCUSDT-PERP", quantity=0.10, group_id="basis"),
]
```

Every entry intent sharing a group_id requires an explicit quantity, and a
symbol cannot appear twice in one decision (grouped or not). A `close` leg
may omit its quantity to mean the whole position — the one way to exit a
leg whose size changed underneath the strategy, for example after a
volume-capped stop reduced it. The strategy checks `ctx.available_symbols`
for every member of a group *before* returning it — one event must already
contain every member, or the engine rejects the decision rather than
waiting across periods for it. Backtest/sim then executes a synchronous
OHLCV approximation. This is useful for strategy research but does not
claim intrabar sequencing, venue atomicity, or guaranteed recovery in
production.

A group is the strategy's request for fill-or-kill, so backtest/sim proves
every leg can fill *as written* before any intent in the decision executes,
and raises `ValueError` if one cannot: a leg with no executable price, a
`close` for a symbol with no open position, or a `close` whose quantity
exceeds the position. These are decision-time errors the strategy can see
and fix on the first bar, so they fail loudly rather than as a skip event.
Once past that gate, a group that the venue only partly fills — margin, bar
volume, or ADV budget — is rolled back with no mutation and recorded as a
`group_unfillable` runtime event with its `failed_reasons`; the ungrouped
intents and other groups in the same decision still execute. While the
account is in margin call, a group's entry legs are refused and each of its
`close` legs fills on its own, as far as its bar allows
([Account margin](accounts-and-margin.md#account-margin)). See
[the grouped-decisions ADR](../../decisions/2026-08-05-grouped-decisions-no-engine-side-waiting.md)
and [its follow-up on close legs](../../decisions/2026-09-07-grouped-close-legs-and-loud-preflight.md).

A simulation keeps a decision queued while it retries the poll that raised
filling it. Three such failures in a row drop the decision and halt the
account with **Persistent Poll Error**, until `reset_halt()`. So a group whose
leg's bar is late fills whole only if the bar arrives before then: the event
first [waits `LiveTrader.COHORT_HOLD`](../../architecture/data-ownership.md#data-acquisition-and-ownership-boundary)
for it, and every poll after that fails until it does. Some errors every retry
repeats, for a decision on one symbol as well as a group:

- a group, or target weights, with a leg that has no bar to fill on
- an entry of a set quantity whose opening price takes it past
  `max_order_notional`, `max_gross_exposure` or `max_net_exposure`
- a limit that adds to a position on the bar that triggers its stop or target

A position carries the group that opened it through every add, close, trade,
and financing record, so it can only be scaled by an intent of that same
identity. That is checked when the order is planned, over the whole batch and
before the first intent executes, so a violation anywhere leaves the book
untouched — in live too, since live order planning replays the same simulated
execution. A fill the broker has already confirmed is always booked: a
mismatch there is a reconciliation concern, not grounds to refuse an
execution the venue has made. See
[the group identity ADR](../../decisions/2026-09-07-group-identity-enforced-at-plan-time.md)
and, for how this constrains `PortfolioWeights`, the [account section](accounts-and-margin.md#account-and-multi-asset--stock-picking-strategies).

Examples include TAIFEX near/next-future/cash-proxy and Binance
spot/perpetual/delivery-future spreads. Every member of one group belongs
to the run's single account. Cross-account or cross-currency execution requires
separate runs and a strategy-owned coordinator with an explicit FX/valuation
model.

Continuous near/next/quarterly aliases are dynamic identities, not exact
contracts. They are orderable only when the selected adapter implements that
explicit route (for example Shioaji's native `TXFR1`); the repository's Crypto orchestration rejects its research-only
continuous series.
A strategy that needs expiry-stable exposure supplies `contract_month` and a
unique canonical `symbol`, or declares a continuous series `roll`, which
the engine rolls on its product's schedule. On that series' switch bar its
market closes fill on the expiring contract, a grouped one on its own, and
its priced intents, a market entry with a stop or take-profit included, are
skipped with the rest of their group; a live run queues the same before the
switch bar
([Rolling a position on the schedule](instruments-and-futures.md#rolling-a-position-on-the-schedule)).
Otherwise roll timing is the strategy's decision; the engine never converts
an exact contract into a rolling alias.

Execution then deliberately diverges:

- **Backtest/sim:** an OrderIntent decided at T is eligible on that symbol's
  first observed raw bar that starts at or after T, the latest availability
  its event had seen. Bar fields, one-bar numeric limits, stops, take-profit,
  margin calls, and estimated costs belong to this deterministic simulation
  model.
- **Live:** each batch of newly completed bars is an event and its ready intent
  is submitted immediately. A delayed symbol may create a second event with
  the same timestamp. Current prices may size requests but local execution
  facts come only from broker reports.

Quantity feasibility does not diverge. `SymbolInfo.quantity_step` and
`min_quantity`, when configured, round explicit and target-derived quantities
toward zero before margin, volume, and risk checks in both modes. A
reduction, a target's included, stops short of a remainder below the minimum,
which no order could close, and leaves the smallest executable quantity instead,
reporting the difference as `quantity_not_executable`; a position already
below it (one opened elsewhere) is skipped as
`quantity_not_executable`, as a venue refuses it. Grouped legs
must preserve their relative scale after rounding. Live adapters remain the
final authority for current venue-specific precision and minimums, and their
prepared result is checked again before submission. Short feasibility does not
diverge either: a short intent or negative weight on spot without short-sale
margin terms, such as crypto spot, fails decision preflight on the emitting bar
in every mode (`SymbolInfo.can_short`).

OHLCV caches are sorted and deduplicated. Of two versions of a bar the later
`available_at` wins, and under the same one the fetch that changed its values,
since a source can revise a closed bar in place; a new version of a bar
already decided is recorded beside the old one (`run_bars` in
[timestamp naming rules](../../architecture/database.md#timestamp-naming-rules)). Mode-specific backlog handling is
defined under [data readiness and staleness](live-operations.md#data-readiness-and-staleness-live-and-sim). Both modes save a per-symbol
watermark in one checkpoint with the decision on its bar, so a cycle that fails
or dies decides the bar again only if it had not saved its decision
([checkpoints](live-operations.md#reconciliation-live-only)). A late symbol at the same
timestamp is processed with any same-timestamp bars already present in cache,
so a waiting target basket can become executable; in sim that decision
replaces what the earlier one on those bars left pending, since a backtest
decides them once. A bar delivered after a
later-starting event was decided is decided at its own start, without the
bars decided there, or off one bar grid at its own availability; how events
are ordered and held is in
[data ownership](../../architecture/data-ownership.md#data-acquisition-and-ownership-boundary).
If a backtest still holds a symbol
without a real bar in the final
event, forced liquidation fails explicitly rather than fabricating a fill
from its last mark; off one bar grid each position closes on its own last bar.

This is a **data-driven event clock**, not a calendar-driven event generator.
Input timestamps must be timezone-aware and every adapter/ETL path must use
the same convention: `ts` is the UTC bar-start instant. A bar becomes eligible
only after its interval close; fixed-duration bars use `ts + timeframe`, while
calendar-aligned bars use the actual segment/session close. Adapters drop a
final still-forming interval, and hold back a newest bar whose close has
passed until the source shows it closed: a later bar appears, one more period
ends, or, for a bar that ends its trading segment, a short settle passes.
Sources keep filling a bar after its close and a decision taken on a short bar
cannot be redone; the rule and its evidence are in
`librae.brokers.base.drop_incomplete_ohlcv`. A poll as long as the bar can
then leave decisions a bar late. A Shioaji date window
returns whole bars only:
intraday bars that start on its dates and daily bars of its trading days, with
the minutes fetched as far either side as those bars reach. Keeping the
vendor's bar start avoids shifting shortened or session-ending bars to an
invented duration. A Shioaji poll without dates is served from the tick
subscription, seeded by `kbars()` from yesterday or, when the trading calendar
says fewer bars than asked for closed since, from as far back as it says they
reach, within the 30 days one `kbars()` query spans; a longer warmup or replay
needs a `warmup_fetcher`. It is verified for futures only; a stock, index or option
symbol needs a date window, and a poll of one raises `ValueError` before any
query, because `kbars()` is capped at 270 queries a session and cannot be
polled. A live or sim run polls without dates, so `LiveTrader` refuses at
construction, before any fetch, a Shioaji-routed symbol that is not a future:
a declared `security_type` other than `FUT`, or none on a `spot` instrument.

`SymbolInfo.calendar_id` is the SSOT for mapping an observed timestamp to its
trading-session label. The built-ins use `24/7`, `XNYS`, and `XTAIFEX`;
unregistered instruments set `instrument_overrides[symbol]["calendar_id"]`.
Standard IDs are resolved by `exchange_calendars`. `XTAIFEX` (15:00 night
open) and `XTAIFEX_1725` (17:25 night open) are Librae extensions that label a
Taiwan-futures night session with its following regular-session date.
`SIFMA_US` is a Librae extension for daily US bond and credit series: its
sessions are the days SIFMA did not recommend a full close of the bond market,
an early-close day included; its first session is 1997-01-02<!-- date-ok -->. Its daily bars
are stamped at the 07:00 ET session open; those hours come from
pandas_market_calendars and are unverified, as SIFMA publishes none.
`sessions_in_range(start, end, calendar_id)` lists any calendar's sessions
between two dates, and `calendar_range(calendar_id)` gives the first and last
session a calendar holds. A bar outside that range is refused as out of
session. Which date a calendar starts from is in `_CALENDAR_START` and
`_CALENDAR_STARTS` in `librae/core/trading_calendar.py`.

`XNYS` reaches further back than the other exchange calendars, but
`exchange_calendars` gives it today's 09:30-16:00 hours throughout. The NYSE
traded 10:00-15:30 in 1970
([NYSE special closings](https://s3.amazonaws.com/armstrongeconomics-wp/2013/07/NYSE-Closings.pdf),
entry for May 1970), closed at 16:00 from October 1974 and opened at 09:30 from
September 1985
([hours history](https://www.davemanuel.com/stock-market-trading-hours-history.php)).
A daily bar from before then is stamped at 09:30 ET, earlier than the real
open, and completes at 16:00. Early closes and late opens of those years are
only partly in the calendar, so do not read intraday times from it there.

Shioaji's clock correction remains adapter-specific and is not a calendar:
`librae.brokers.shioaji_time.shioaji_kbar_starts` turns its raw kbar stamp, a
Taipei wall clock posing as UTC that marks the minute's end, into the UTC
minute start. Some TAIFEX futures' kbars give the trades matched at a
segment's closing instant a minute of their own, stamped one past the close;
on the TAIFEX calendars `librae.brokers.shioaji_time.fold_closing_minutes`
merges that minute into the segment's last one, so those trades count toward
the session they closed. The adapter applies it; a caller that reads kbars
itself applies it to the start-stamped minutes before stamping `available_at`.
Stock and index kbars are not covered: whether theirs do the same is
unverified.

Session bars follow the venue's attribution rule. Intraday buckets count from
each segment's open (`XTAIFEX`: 15:00 night, 08:45 day), so a bucket the
segment cannot fill stays as that segment's last, shorter bar. D1, W1 and MN
bars are cut by trading-day label and hold the segments their `session_mode`
reads ([Daily futures bars](instruments-and-futures.md#daily-futures-bars-timestamps-costs-and-rolls)): an `extended` TAIFEX D1 bar is the previous night plus the day
session, stamped at the night open; a `regular` one is the day segment,
stamped at the day open; an `overnight` one is the night alone, stamped at
the night open and closing at the night close. Each is labelled with the
day-session date, and a session with no night (before TAIFEX opened one,
after a traded Saturday, or on an evening TAIFEX cancelled it) has no `overnight` bar. The basis is TAIFEX's
[after-hours trading Q&A](https://www.taifex.com.tw/file/taifex/CHINESE/4/AHTradeQA_ch.pdf)
(2025-06-23 edition<!-- date-ok -->): Q3 assigns night-session trades to the next regular
session, and Q11 publishes each session's prices separately. TradingView's
`TAIFEX:TXF1!` builds the same 60-minute bars, stamped at their start
(observed for 2026-11-02<!-- date-ok -->: the 08:45 bar was O/H/L/C
45000/45265/44700/45057).

Segments are half-open: `XTAIFEX`'s are `[15:00, 05:00)` and `[08:45, 13:45)`
under its current hours (earlier hours, and no night segment before TAIFEX
opened one, are in `_SESSION_HOURS` in `librae/core/trading_calendar.py`),
so the last day minute starts at 13:44. A minute starting at a close or later
belongs to no bar of that session: resampling drops it with a warning rather
than opening a one-minute stub bar. An adapter whose vendor puts the closing
trades in such a minute folds them into the last one first. An execution is an
instant, not a bar: a fill stamped at a close, or between segments, counts
toward the session that last traded (`execution_session_label`), and that is
the session its ADV budget books; one stamped after a close is logged.

Mitake (三竹) charts differ (a user's observation, unconfirmed by any Mitake
document): they stamp intraday bars at their end and align hourly bars to the
clock, so day-session hourly bars split differently, and bars that do split
alike carry labels one bar length apart.

`MarketDataSubscription` is the immutable raw-data identity: `symbol`,
canonical `timeframe`, resolved `calendar_id`, `session_mode`, `data_source`,
and `instrument_type`. Primary/auxiliary role is intentionally not part of
that identity. `RunConfig.session_mode` supplies its session dimension.
`extended` (the default) means all sessions exposed by the data
source, including regular hours; `regular` excludes prints outside the venue's
regular session (on the TAIFEX calendars, the day segment); `overnight` is
only the segment outside it, which only the TAIFEX calendars define (their
night). `validate_session_mode` in `librae/core/trading_calendar.py` says which
calendar takes which mode. Any mode but `extended` is part of `config_hash`, so backtest caches cannot
reuse a run built from another bar set; `extended` is left out, so a config
that never names a session mode hashes the same as one that sets `extended`.
Stored run bars carry all six
dimensions; run metadata stores the exact primary identities so readers never
fall back to a broad run-level source/type match. Concrete adapters reject
every mode but `extended` until they can honor it; an
injected callable is caller-owned and must already return bars matching the
configured mode.
Direct `Backtest(...)` construction declares the same identity with its
`primary_subscriptions` keyword, which a multi-symbol frame requires: whether
the symbols' bars start on one grid, which decides how events are ordered, is
read from their calendars. When
`config` is supplied, the resolved instrument routes are authoritative and a competing supplied identity is
rejected. The present event loop accepts one primary timeframe only; auxiliary
frontier ordering is intentionally outside this foundation.

Every normalized row has two UTC facts: `ts` is the canonical bar start and
`available_at` is the earliest instant at which that currently supplied row
version is safe to observe. A late publication or correction can therefore
make `available_at` non-monotonic across increasing `ts`. A provider time later
than the fixed/calendar completion floor is preserved; an earlier value is
rejected. If Librae cannot establish the floor (for example, a calendar-sized
extended-hours bar without a provider publication time), normalization fails
closed rather than inventing one. For extended intraday data, the floor is the
source-declared `available_at`, or the nominal fixed duration from `ts` when it
is absent; the regular-session calendar does not prove provider-specific
after-hours bucket anchors.

Calendars own session labeling and resampling boundaries only. The engine
still does not manufacture bars or infer suspensions, vendor outages,
settlement days, or missing observations. The current TAIFEX implementation
uses XTAI trading dates as its holiday-session source, including the days
Librae corrects ahead of an `exchange_calendars` release (see
[Layout](../../architecture/engine-design.md#layout)); users requiring a
product-specific exceptional closure must provide already filtered data.
Cross-market baskets must provide coherent event labels; broker submissions
remain sequential reductions-then-additions, not exchange-level atomic.
`PortfolioWeights` expresses a desired portfolio state, not a transactional
all-or-none order. Live target legs are replanned only after the previous
broker fill is confirmed, using actual cash and positions, so slippage and
confirmed fill outcomes change the remaining quantities instead of preserving a stale
precomputed basket.

Acknowledgement is not execution: a status alone never changes positions,
and every report commits only its confirmed fill delta, which a part-filled
order's `cancel_pending`, cancelled or rejected report can carry too.
Submitted, accepted, partial and `cancel_pending` orders remain in a durable,
serial queue and are polled before another strategy decision. Repeated
cumulative reports are idempotent; filled quantity, notional, commission,
and tax can only advance. Live fills carry no slippage cost, because the
broker price already embeds it; slippage is measured instead as each order's
signed implementation shortfall, `(average fill − reference) / reference`,
positive when adverse for either side. The reference is the price the order
was sized against when it was planned: a deferred rebalance leg uses the bar
it was re-planned on and a flatten exit the last stored mark, so delay before
planning is not counted. Cancelled/rejected orders halt dependent work. A
placement that raises has one of two outcomes:

- **Definite refusal** (the adapter raised `OrderRejectedError`): the order
  is recorded as rejected, with no lookup, and the alert carries the venue's
  reason. As for any rejected order, an ungrouped order halts the account
  and a grouped leg fails only its group; an `account_fault` refusal halts
  the account either way. A drawdown or flatten exit is the exception (see
  [`max_drawdown_rate`](execution-and-risk.md#execution-policy-risk-controls-and-portfolio-diagnostics)). Nothing stays unresolved.
- **Unknown outcome** (any other exception): the engine looks the order up
  by client id. If it is not found, the whole account halts with
  *Ambiguous Order Placement*, grouped or not, and the order stays tracked,
  so `reset_halt()` refuses until it resolves.

Before an `open`/`add` order is submitted, its requirement is checked against
the broker's free balance in the account currency (`get_balance()["free"]`).
The requirement is the entry's initial margin plus its costs at the limit price
or the last close, less the initial margin that exits queued ahead of it in its
group release (`librae.core.margin.initial_requirement`), so a margin product
needs its initial margin, not its notional. An exit releases its initial
margin, not its proceeds: the free balance already counts its unrealized PnL. The ledger still sizes every order and
is never overwritten: the check never resizes an entry, it only withholds one,
for example when a withdrawal left the account holding less than the ledger.

- An entry the free balance cannot cover, or whose requirement or balance
  cannot be read, is not submitted. Each time, a `decision_skipped` event
  (reason `insufficient_free_balance` or `free_balance_unavailable`) names the
  requirement and the free balance or the error. The alert does too, but only
  once per cause and symbol until a check for that symbol passes or
  `reset_halt()`.
- Nothing halts. The orders queued after it still go out, and a target
  rebalance stops until the next bar's decision.
- A group is checked once, before its first leg is sent, since its legs go
  out serially and withholding a later leg would leave the earlier ones
  unhedged. Its entry legs are charged in full, and only the exits queued
  before its first entry are credited: an exit queued after it has released
  nothing when the entry goes out. A rotation funded by its own exit must
  therefore list the exit first. A group that fails is cancelled whole, exit
  legs included, before anything is sent. Whether a group has sent a leg is
  checkpointed, so after a restart one that had not is still checked and one
  that had is not.
- Ungrouped exits (`reduce`/`close`) are never checked.
- An adapter without `get_balance` skips the check and logs a warning.

While an order remains active, polling still refreshes the OHLCV cache,
heartbeat, and staleness state, but it does not run a new strategy decision.
It still marks the open book on each poll's newest completed bars and checks
[`max_drawdown_rate`](execution-and-risk.md#execution-policy-risk-controls-and-portfolio-diagnostics), since a `day` or `gtc` limit with no timeout can
hold decisions for days; the equity curve and periodic status wait for the
next decided bar, and periodic reconciliation for the order to end.
An optional local wall-clock timeout cancels an over-age order, preserves any
confirmed partial fill, and halts dependent work for review. A timeout's
cancel the venue takes without ending the order, such as one answered
`cancel_pending`, keeps the order tracked, and a later cycle fails it as the
timeout would once the venue confirms it ended. A cancel the
engine sent goes out at most once per cycle, and not again while the venue
reports it `cancel_pending`; one the venue turns down, leaving the order
working, is sent again, and so is one whose status a later cycle cannot read
or apply, since the venue may have put the order back to work. A status read
that fails, other than with an answer the executor refuses, fails the cycle
before the order's timeout, and the next cycle reads again. The poll error
names the order: a read the venue left unanswered (`BrokerUnavailableError`)
alerts, and halts only once the reads have failed as long as reconciliation
may go unanswered, while any other failure halts once it persists (persistent
poll errors, below). An order the venue reports `cancel_pending`
on its own is polled until it ends, and is under its timeout again if it
reverts to working. An order still tracked with nothing ending it alerts
**Order Stuck**, naming it and repeating while it lasts, and the engine keeps
waiting rather than cancelling or halting: an engine cancel the venue has not
confirmed a cycle after the one that first found it so, a cancel the venue
started on its own that outlasts the order's timeout, and an order still
working one bar after placement with no timeout, by when the strategy has
skipped a decision behind it. A status report that cannot be read or applied
to its order (a status the executor does not know, another order id, a cumulative
fill that went backwards) leaves the order tracked and under its timeout,
alerts naming it, repeating while it lasts (see the runbook's
[lasting problems](../operational-runbook.md#lasting-problems)), and lets the
rest of the cycle run; at startup it still fails closed, unless the order is
past its timeout, which cancels it. While an operator
flatten is pending, the order poll leaves every tracked order to it: the
flatten reads, books and cancels each one, so an order past its timeout, ended
by the venue or filled past a risk limit, or one whose status cannot be read
or applied, does not halt the account first, which would refuse the flatten.
A queued order is dropped, never sent. A request that arrives mid-cycle takes
effect at the next order the cycle reaches.
Operational/error
halts cancel tracked strategy orders. A drawdown
breach instead clears the pending strategy decision and keeps its emergency
reduce/close queue active until broker reports reach a terminal state,
including across restart. Local stop/take-profit parameters remain
simulation-only because they cannot be inferred later from a completed range.
Protective live orders require a broker-native implementation.

Every exposure-increasing live fill is checked again against confirmed
position, gross, and net limits, whether a status read or a cancel's answer
carries it. A breach halts the account, also for a grouped leg whose failure
would otherwise cancel only its group; a flatten submitting its exits is not
interrupted by one, and a halted account's cancels are not checked.

The engine gives feature functions the last `ExecutionPolicy.warmup_periods`
(default 720) bars, and keeps `ExecutionPolicy.history_periods` bars, longer
only for the ADV lookback, as an all-symbol startup readiness condition.
Initial responses are counted after timestamp de-duplication and source-declared
`available_at` filtering. If fewer usable completed bars arrive, the engine
retries the selected adapter or `warmup_fetcher` with bounded 1x/2x/4x history
requests; a full window that does not reach back to a sim's watermark keeps
doubling until it does, up to its largest replay below. In sim the window must also reach at
least one bar at or before the watermark, so a warmup of one bar cannot skip
the bars in between. It keeps strategy and feature evaluation disabled, leaves event
watermarks unchanged, and emits an edge-triggered `warmup_incomplete` runtime
diagnostic if the window is still short. Once the largest request stops
returning new history, later polls fetch only bars newer than the cache and
repeat the largest request at doubling poll intervals, capped by
`LiveTrader.WARMUP_REPROBE_MAX_INTERVAL_POLLS`; a repeat that finds older
history is retried on the next poll. After every symbol is ready, each poll
asks for the newest few bars and widens the request until it reaches the
newest cached one, so bars that closed while a poll failed, or that a source
held back and released together, are not skipped. Live stops early when the
source answers with fewer bars than asked, as a count-based source then has
nothing older; a source that serves intraday requests in whole days can leave
a hole there and thin the feature window. A sim replays every bar, so it
widens past a short answer too, until the answer reaches the bar the trading
calendar expects after the cached one; a market closure therefore costs no
wider request. When the source holds nothing back to it within the largest
replay, the sim keeps the bars it holds and does not replay across the hole:
it waits as for a warmup its source cannot fill (`warmup_backfill_exhausted`),
repeats the wider request at the doubling intervals above, and merges only an
answer that bridges the hole. An answer longer than the replay bound below
stops the sim as a backlog instead. A custom
`warmup_fetcher` remains responsible for returning completed observations and
for any DB-first/API gap-filling policy.

This implementation favors
daily/session correctness over high-frequency throughput; lower strategy
frequency reduces load but does not remove clock/order-state synchronization
requirements.
