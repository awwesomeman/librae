# Futures positions roll in the engine, on the product's schedule

Date: 2026-12-10
Status: Accepted

## Contents

- [Context](#context)
- [Mainstream practice](#mainstream-practice)
- [Decision](#decision)
- [Live roll: until a strategy graduates](#live-roll-until-a-strategy-graduates)
- [Testing](#testing)
- [Implementation plan](#implementation-plan)
- [Alternatives considered (not adopted)](#alternatives-considered-not-adopted)
- [Consequences](#consequences)
- [Decision needed from the maintainer](#decision-needed-from-the-maintainer)
- [Sources](#sources)

## Context

A dated futures contract stops trading at expiry, and a TAIFEX index futures
position still open then is cash-settled. Continuous exposure therefore needs a
roll even for a strategy that only ever trades the nearest month: close the
expiring contract and open the next at the same quantity. The price gap between
the two months is the calendar spread, not profit or loss.

Today librae refuses to carry a position across a contract change and tells the
strategy where to exit (`_RollGuard` in `librae/backtest/engine.py`,
`Context.exit_before_roll`). Where the change is comes either from a `contract`
column naming each bar's contract (backtest only), or, for a registered TAIFEX
alias read from its own source, from the venue's alias rule, under which the
alias moves partway through the final settlement session
(`final_settlement_follows` in `librae/core/taifex.py`). Sim and live apply only
the alias rule. The rules are in
[Which roll rule applies](../guides/engine-usage/instruments-and-futures.md#which-roll-rule-applies)
and the [backtest data contract](../guides/engine-usage/backtest.md#backtest-data-contract).

A strategy that wants continuous exposure closes and reopens by itself, which is
easy to get wrong (the spread booked as P&L, costs charged on one leg) and
differs between modes. Issue #519 asks for one engine roll shared by backtest,
sim and live: the strategy states the exposure it wants and the engine rolls by
a per-instrument rule; fills use the actual contracts' prices; both legs pay
costs; the spread is not P&L; signals may use an adjusted series; live starts
with two orders and may later use a TAIFEX calendar-spread order; contract
identity comes from the data (the contract behind each bar).

Six facts shape the design:

1. Every price the engine applies to a position (fill, mark, stop,
   take-profit, margin, volume cap) comes from the symbol's bar. After a roll the
   position is in the new contract, so from that bar on the symbol's bars must be
   the new contract's. A roll on any bar other than the series' own switch leaves
   bars priced on one contract while the position is in the other.
2. The two legs need two prices at one instant, the old contract's and the new
   one's. A continuous bar carries one.
3. Live sends orders after a bar completes, before the next bar exists, so it must
   know one bar ahead that the next bar belongs to another contract. A label on
   each completed bar is not enough.
4. Live orders for an alias go to the alias itself (`TXFR1`), which Shioaji
   resolves to the month it points at when the order arrives, and positions are
   read the same way (`ShioajiAdapter.get_position` matches the alias's code and
   its `target_code`). Once the engine holds the next month while the alias still
   points at the expiring one, both resolve to the wrong contract.
5. Live applies each broker fill on its own (`apply_execution_fill` in
   `librae/core/executor.py`): a close deletes the position and an open creates
   one with `entry_at` at the fill and `periods_held` zero. Live reconciliation
   compares the ledger's entry price with the broker's average price
   (`_position_books_match` in `librae/live/engine.py`), so the ledger's basis
   must be the held contract's fill.
6. The expiring TAIFEX month trades until 13:30 on its final settlement day
   (`taifex_last_trading_close`), including the after-hours segment that opens
   that trading day. The after-hours session TAIFEX calls the last trading day's
   does not list the expiring month [1]; since US index futures expire in that
   session, it is the evening after the last trading day's regular session,
   after the TAIFEX index month has expired. A position still held at 13:30 is
   settled at the final settlement price, outside any order the engine sends.

## Mainstream practice

Bracketed numbers refer to [Sources](#sources); each was read in the original.

- **LEAN.** "The continuous Futures contract isn't a tradable security. You must
  place orders for a specific Futures contract" [3]; `Mapped` is the currently
  selected contract. On a rollover LEAN raises a `SymbolChangedEvent`, and the
  documented handling liquidates the old contract and market-orders the new one
  in the algorithm's own code [4]. Mapping modes decide when the contract
  changes: `LastTradingDay` "maps on the previous day of expiration of the front
  month", `FirstDayMonth`, `OpenInterest`, `OpenInterestAnnual` [5].
  Normalization modes stitch the prices: `ForwardPanamaCanal` (the first contract
  has the true price), `BackwardsPanamaCanal` and `BackwardsRatio` (the last
  contract has it) [5]. Adjusted prices use "the entire Futures history" [2],
  applied bar by bar from a factor file [6].
- **Zipline.** `continuous_future(root_symbol, offset, roll='volume',
  adjustment='mul')` [7]. `CalendarRollFinder` rolls at the contract's
  auto-close date; `VolumeRollFinder` rolls when the back contract's
  previous-session volume exceeds the front's, near auto-close [8]. History is
  adjusted, additively or multiplicatively, by the difference between both
  contracts' closes on the session before each roll, applied to the rows before
  it [9].
- **NautilusTrader.** A continuous future is a bar series spliced from
  caller-supplied transitions, each naming the pre- and post-roll contract and a
  price for each; four adjustment modes (backward or forward, spread or ratio).
  "The engine does not discover rolls, choose contracts, or infer roll prices:
  that is the caller's responsibility" [10].
- **backtrader.** `RollOver` is a data feed that switches to the next
  contract's feed when `checkdate` and `checkcondition` allow, copying raw
  OHLCV [11].

What this design takes from them:

- Orders and positions are on real contracts, and a roll is two ordinary orders,
  closing the old contract and opening the new (LEAN); the continuous symbol is
  the strategy's handle, not something traded.
- The schedule is chosen per product. For TAIFEX index futures it is of the
  `LastTradingDay` kind: hold until the session before expiry. Liquidity
  schedules (Zipline's volume roll, LEAN's open-interest mapping) depend on data,
  not the calendar.
- A transition is the old and new contract with a price for each at one instant
  (NautilusTrader). The same pair fixes the adjustment, as Zipline takes both
  contracts' prices at the roll.
- Features may read an additive adjustment, but only back to the contract held
  at the decision, never to a later one (LEAN's whole-history adjustment is the
  case to avoid).

Where it departs: none of these engines rolls a position. LEAN puts the roll in
the algorithm, NautilusTrader leaves it to the caller, and the Zipline and
backtrader code read only selects and splices data. librae rolls in the engine
because the requirement is one rule in three modes, and because order routing,
the ledger, reconciliation and halts must know the held contract anyway; in
strategy code a roll would mean trading each dated contract as its own symbol.

## Decision

### 1. A strategy opts in per instrument and keeps trading the continuous symbol

`instrument_overrides.<symbol>.roll: true` declares a rolled symbol. It is valid
only on a continuous series (`continuous_alias: true`) of a product that has a
roll schedule (§2), with bars no longer than one session (a switch cannot fall
inside a `W1` bar), in backtest or sim. Config validation refuses it:

- in a `live` run, until the live roll is built (see
  [Live roll](#live-roll-until-a-strategy-graduates));
- on a registered next-month alias (`TXFR2`, `MXFR2`, `TMFR2`). The registry
  records no rank, so without an explicit refusal such an alias would pass and
  roll on the front month's schedule. A declared series is held to the front
  month by its `contract` column (§3).

The strategy orders the continuous symbol as now, and `Context.positions` stays
keyed by it. The engine routes each order to a dated contract: an exit to the
contract the position holds, an entry to the contract the schedule names for
the bar it fills on.

Without the key nothing changes. The guard, `exit_before_roll` and the alias
rule stay as they are, so a strategy that relies on being flat over the switch,
whether it never holds into the settlement session or exits at that session's
first open, keeps its config, results and checkpoint. Rolling by default would
roll such a strategy a session before its own exit, charging two extra legs and
diverging from its backtest. A run may hold rolled and unrolled symbols side by
side, so the key is per instrument, not per run.

A rolled symbol never appears in `exit_before_roll`, and the alias rule is not
accepted for it: its bars must name their contract (§3).

Only the nearest month (rank 0) is rolled. Far months and quarterly contracts
plug into the same mechanism with their own schedule (§2) when a strategy needs
them.

### 2. The schedule belongs to the product

The product spec (`ProductInfo` in `librae/config/symbols.py`) carries the roll
schedule: for any session, which contract a rolled series holds. For TAIFEX
index futures (TX, MTX, TMF), a month is held until the session before its
final settlement session; from the first bar of that session the series holds
the next month. The final settlement day is `taifex_final_settlement_day`,
which already defers past closures.

Why that session rather than the settlement session itself, whose segments
still trade the expiring month until 13:30 (fact 6):

- A roll that does not complete halts (§4, and the live roll). Rolling a
  session early leaves a whole session for an operator to complete or flatten
  before the contract is cash-settled outside the ledger; a roll on the
  settlement session leaves at most until 13:30.
- Both legs trade in an ordinary session, not in the expiring month's last,
  shortened one. That its book is thinner there is expected, not verified
  against trade data.
- It is one instant per contract for any bar size up to a session, the session's
  start, and it is the `LastTradingDay` choice of a mainstream engine [5].

The schedule is known in advance, so live can act one bar ahead (fact 3), and
backtest and sim check the data against it instead of reading the roll from the
next bar's label. All modes therefore roll on the same bar.

Other products and ranks differ only in the schedule. A quarterly or far-month
contract rolled a fixed number of sessions before its own last trading day is
another calendar function like this one. A liquidity rule (volume or open
interest crossing over) must still be known one bar ahead, from data observed by
the decision bar, so it would come with the data rather than the calendar.
Neither is built until a product needs it; the switch bar (§4) and the records
(§6) do not change.

### 3. A rolled symbol's bars follow the schedule and carry the old leg's price

In every mode, the bars of a rolled symbol are the held contract's own raw
bars, with two columns:

- `contract` on every bar, `<product><YYYYMM>` (for example `TX202701`), equal to
  the schedule's contract for that bar. A mismatch makes a backtest raise before
  the first bar, and halts a sim (`Contract Schedule Mismatch`).
- `previous_contract_open` on each switch bar (the first bar of a new contract)
  and on no other bar: the expiring contract's price at the switch bar's open.
  The bar's own open is the new contract's. A switch bar without a positive
  finite value raises or halts in the same way.

This is the transition record NautilusTrader asks the caller for [10], kept on
the bar it belongs to. Neither column reaches `Context` bars, as `contract`
does not today. Auxiliary frames of a rolled symbol never execute and are not
checked.

No vendor's continuous series follows this schedule: a venue alias switches
inside the settlement session, at a time bars do not show, and other series
switch on their own rules. librae provides one function that builds the series
by the schedule from per-contract bars (a frame per dated contract), adding both
columns. Backtest data preparation and a sim data route call the same function,
so the modes see the same splice. Which store supplies the per-contract bars
stays the caller's choice, as all data acquisition does.

### 4. Backtest and sim: the switch bar

Backtest and sim share the core executor (`librae/core/executor.py`); the roll
is one function there. At the open of a switch bar, before anything else fills
on it, a held rolled position is processed in this order:

1. Market exits of the position (a strategy close or reduce, the close of a
   reversal, a queued engine exit such as a margin-call reduction) fill on the
   held contract at `previous_contract_open`.
2. What remains rolls: a close leg on the held contract at
   `previous_contract_open`, then an open leg of the same side and quantity on
   the new contract at the bar's open.
3. Market entries and adds fill on the new contract at the bar's open, as on any
   bar.
4. An intent carrying a price (a limit, stop or take-profit) for the symbol,
   whether decided on the previous bar or resting, does not execute on a switch
   bar. It is resolved as `decision_skipped` with reason `contract_roll`: its
   price was set against the old contract, live could not translate it before
   sending, and skipping it in every mode keeps the modes alike.

A position closed in step 1 is not rolled, so a strategy that exits on a switch
bar pays for one leg, not three. Stops and take-profits are then checked on the
new contract, as on any bar.

Roll legs:

- each pay the cost model's commission, slippage and tax, like any fill;
- are not capped by bar volume or ADV, and not refused for minimum notional or
  margin. The roll leaves exposure unchanged; the old contract's volume on the
  switch bar is not in the data; and a partial roll would split one symbol across
  two contracts, which the ledger does not model. For the same reason step 1's
  exits are not volume-capped on a switch bar, whose volume is the new
  contract's. This understates impact for a position large relative to the
  contracts' volume. The account's margin is judged after the bar, as on any
  bar;
- need the open leg's side tradable on the switch bar (`can_buy` or
  `can_sell`); otherwise a backtest raises and a sim halts. The old contract's
  tradability is not in the data and is assumed.

The two legs are ordinary fills: the close ends the position on the old
contract and the open starts a new one on the new contract, with its own entry
price, costs, `entry_at` and `periods_held` (§6). The open takes the closed
position's `group_id`, so the strategy's later intents under that group are not
refused, and its stop and take-profit moved by the roll spread (the bar's open
minus `previous_contract_open`): dropping them would leave the position
unprotected without the strategy deciding it, and unmoved they would sit at the
old contract's prices. The held contract needs no new state: it is the
schedule's contract at the position's `entry_at`, since entries and adds go to
the scheduled contract and every roll restarts the position.

The end-of-contract checks apply to the held contract: one held past its last
trade raises in a backtest and halts a sim (`Contract Bars Ended`), which can
only happen when the data stopped or the run halted before the switch. Every
other way a backtest raises on a switch bar halts a sim instead.

### 5. Live

A `live` run refuses `roll` at config validation (§1). The design to build when
a rolled strategy graduates to live is under
[Live roll: until a strategy graduates](#live-roll-until-a-strategy-graduates).

### 6. Accounting and records

**Each leg is its own trade.** LEAN's documented roll is the same two orders,
liquidating the old contract and ordering the new [4]. The roll writes two
ordinary position events at the switch bar, both with reason `roll`: a `close` on the old
contract and an `open` on the new one, each paying its own costs. The close is a
closed trade like any other, in `closed_trades`, `BacktestResult.trades`, the
trade count and the lifecycle analytics; the open starts a new position and
lifecycle, and is an entry anchor like any other. Reports label or filter roll
trades by their reason.

The spread never becomes P&L because no position is marked across the switch.
For a contract only costs and realized P&L move cash (`cash_notional` in
`librae/core/executor.py`): the close realizes the old contract's move from its
basis to `previous_contract_open`, net of that position's entry costs and its
own; the open pays its costs and starts at its own fill, marked from then on by
the new contract's bars. At the roll's instant, equity therefore changes by the
two legs' costs only. Lifecycle excursions need no rule either: a lifecycle's bars lie
between its events, all on one contract, and an event bar contributes only its
fill price (`compute_trade_lifecycle_outcomes`).

After a roll `Context.positions` shows the new position: the open leg's entry
price, with `entry_at` and `periods_held` restarting at the roll, as a strategy
re-entering itself would see. A strategy whose exits depend on holding age or on
its first entry across rolls measures them itself, for example on the adjusted
series of §7.

One analysis rule remains. A forward walk from an anchor over a rolled symbol's
bars (`compute_trade_entry_outcomes`, `compute_signal_outcomes`, through
`_walk_forward_matrices`) ends at the anchor's contract's last bar, so a horizon
never crosses a switch bar, where the raw spliced bars would turn the spread into
a `forward_return`, MFE or MAE. Longer horizons are missing, as past the end of
the data.

**Position events gain `contract`**, the contract each fill traded, NULL for a
symbol that is not rolled. Without it a trade list shows a close and an open at
one timestamp at prices a spread apart, with no way to tie either to a broker
statement.

**Database.** `position_events.contract TEXT`, nullable. librae owns the table,
so this is a schema change: `librae/db/timescale_init.sql` and
`CURRENT_SCHEMA_REVISION` in `librae/db/schema.py` move from 14 to 15, and each
deployment migrates its database (`ALTER TABLE position_events ADD COLUMN
contract TEXT`). The revision gate refuses an unmigrated database, so the change
is breaking (`!` and a `BREAKING CHANGE:` footer). No CHECK constraint changes:
event types are unchanged, `roll` is a reason, `contract_roll` is a
`decision_skipped` reason, and halts are `halted` runtime events with detail.

**Checkpoint.** Unchanged for backtest and sim: the held contract follows from
the schedule and the position's `entry_at` (§4). The live roll adds a field
(below).

### 7. Signals: raw prices execute, adjusted prices are point-in-time

Every price the engine uses is the held contract's raw price. A strategy may
read an adjusted series for its features, built from the same two columns the
roll uses. Each switch bar's roll spread is its `open` minus
`previous_contract_open`; `offset(t)` is the sum of the spreads of switch bars
up to bar `t`. Seen from a decision at bar `t`, an earlier bar `t'` adjusted to
the contract held at `t` is `raw(t') + offset(t) - offset(t')`: back-adjustment
as of `t`. It uses only bars up to `t`, and it does not depend on where the data
starts, so a backtest over years and a live warm-up window give the same value.
Its changes from bar to bar are the rolled position's P&L in points before
costs. The adjustment is additive rather than a ratio because futures P&L is
linear in points times the multiplier.

The trap is back-adjusting the whole sample once, to the last contract in the
data: every earlier value then carries rolls that came after it. LEAN adjusts
with the entire history [2]. A feature on such a series uses information a live
run could not have had at that bar, and
`librae.testing.validate_feature_causality` catches it, since a prefix that ends
before a roll yields other values than the full history.

librae provides `offset` per bar and the forward-adjusted series
`raw - offset` (the first contract true). That series is point-in-time, but its
level depends on where the data starts: it drifts from the raw price by every
earlier spread, without bound over years of rolls, and can turn negative. The
rule for features:

- differences of the forward-adjusted series (returns in points, ranges, the gap
  between two averages) are the same in every mode and may be precomputed;
- anything divided by a price (percentage returns, ratios, volatility as a
  fraction) takes a raw price as its denominator, or is computed on the window
  shifted by `offset(t)` to the contract held at `t`;
- a feature on price levels is computed on that shifted window, on its own row
  or at the decision from `Context.market_data` history.

## Live roll: until a strategy graduates

Live is refused now (§1). Nothing below is built until a rolled strategy is
ready for live; it records what the live roll must do and the questions still
open.

**Planning.** The roll is planned by the engine, not from the strategy's
decision. After bar k, if the schedule puts bar k+1 on a contract other than the
one held, the engine queues the roll even when `on_bar` returned nothing (today
`_execute_live_decision` returns early on an empty decision) and ahead of an
active target rebalance (`_live_rebalance`), whose next leg replans from the
rolled book. The queue follows §4: exits to the held contract, the roll's close
to the held contract, the roll's open to the new contract, entries to the new
contract; priced intents skipped. As today, the whole queue is prepared and
checkpointed before its first order is sent.

**Timing.** Each queued order of a switch carries a persisted `not_before`, the
switch bar's start, and is not sent earlier. A switch is always at a session
start, so bar k is always a session's last bar and its decision is made while
the market is closed. Whether ordinary decisions made on a session's last bar
should wait the same way is a general live question this design does not
settle.

**Orders.**

- Every order of a rolled symbol names a dated contract: `contract_month` and
  the `venue_symbol` its adapter resolves for the product and month, with
  `continuous_alias=False`; `OrderRequest` already carries both. The resolved
  venue symbol is stored in the request, so a restart finds the same contract.
- Roll legs are market orders, the close first; the open goes out only after the
  close filled, which the existing rule that live never sends an entry while the
  ledger still holds the symbol already enforces
  ([reversing a position](../guides/engine-usage/order-contracts.md#reversing-a-position)).
  Close first, because a failure after it leaves the account flat, where open
  first would leave it holding twice the exposure and margin.

Each leg is applied by `apply_execution_fill` as an ordinary fill (fact 5), as
in §6; the open leg's request takes the closed position's `group_id`, a field
`OrderRequest` already has.

**Failures halt.** A roll that does not complete halts the account with
`Roll Incomplete`, naming the contracts and quantities held: either leg ending in
any way but filled, or the open leg refused before sending because the broker's
free balance is unreadable or short (`_drop_unfunded_entry` drops an ordinary
entry; dropping a roll's open would leave the strategy flat without deciding to
be). The book is consistent at each step: the old contract, flat, the new
contract. Nothing retries; the operator completes the roll or flattens. Pausing
entries does not drop a roll's open, and `_post_fill_risk_halted` does not judge
it as an entry, since the roll leaves exposure unchanged. A halt before the
switch leaves the expiring contract held; once the scheduled roll passes
without running, the engine alerts (`Roll Skipped While Halted`).

**Persisted state.** The one new field is each queued order's `not_before`,
which changes the checkpoint's shape. A restart finds one of four states, all
handled by the existing serial queue: the close not sent; the close sent with no
answer, resolved by the lookup by client order id; the close filled and the
open not sent, with the ledger flat; the open sent with no answer, resolved the
same way.

**Reconciliation** reads positions per dated contract: for each rolled symbol,
the held contract, the scheduled contract and the contracts of queued roll legs
(at most two distinct). A broker position on any of them that the ledger does
not hold, or a different quantity or price, halts as today, and the orphan-order
check lists open orders per contract the same way. The ledger's entry price is
the open leg's fill, which is what the broker reports as the average price, so
`_position_books_match` holds unchanged.

**Open questions.**

- Sending both legs at the night session's 15:00 open: whether that instant is
  still inside the opening call auction, how thin the book is then, and how far
  behind the open a poll sends. This decides between `fok` (no partial leg, but
  killed by a thin book) and `ioc` with handling of a partial leg.
- Shioaji's resolution of a product and contract month to a venue contract.
  The adapter resolves dated contracts only by venue code today, and checks
  `delivery_month` against the requested month.
- A TAIFEX calendar-spread order replacing the two legs: one order, one fill
  giving both legs' prices, §6's records unchanged, no state between legs.
  Whether Shioaji exposes spread orders is unverified.

## Testing

Each new test fails on the code before the change that adds it.

- **Schedule.** The switch session for each contract month, including a
  settlement deferred past a closure; the first bar of that session for `D1`
  in each `session_mode` and for an intraday timeframe.
- **Opt-in.** `roll` refused on a `W1` symbol, on `TXFR2`, `MXFR2` and `TMFR2`,
  on a product without a schedule, and in a `live` run.
- **Data contract.** An off-schedule `contract`, and a missing, misplaced or
  non-positive `previous_contract_open`, raise in a backtest and halt a sim.
  Symbols that are not rolled behave exactly as before: the existing roll guard
  tests (`tests/engine/test_taifex_roll.py`) pass unmodified.
- **Spread is not P&L.** Two contracts with flat prices and a large spread, long
  and short: equity changes by the two legs' costs only.
- **Switch-bar order.** A whole close fills on the old contract and nothing
  rolls; a reduce fills on the old contract and the rest rolls; a reversal; an
  add after the roll; a priced intent skipped with `contract_roll`; a stop
  moved by the spread; an untradable open-leg side raises or halts.
- **Records.** Two events with `contract` and reason `roll`; the roll close is a
  closed trade and the open a new position with `entry_at` at the roll, the
  closed position's `group_id`, and its stop and take-profit moved by the
  spread; the sum of `closed_trades`' net P&L equals the change in equity.
- **Analytics.** A forward walk from an anchor (entry outcomes, signal
  outcomes) ends at its contract's last bar: no horizon crosses a switch bar.
- **Backtest equals sim.** The same spliced bars feed a `Backtest` and a sim
  runtime (the harness in `tests/engine/test_bar_grid_alignment.py`), with a
  strategy holding across two switches and exiting on a third switch bar: the
  position events (timestamp, contract, type, price, costs), the equity curve and
  the closed trades are identical. A sim restarted between the decision bar and
  the switch bar gives the same result.
- **Signals.** The adjustment as of a bar is the same computed from the full
  history and from a window that starts later; the forward-adjusted series passes
  `validate_feature_causality`, and a whole-sample back-adjustment fails it.

The live roll's tests (live against backtest with a fake adapter, each leg's
failure, a restart in each queue state, reconciliation per contract, the
Shioaji resolver as an `sdk_contract` test) come with the live roll.

## Implementation plan

Each PR merges on its own and leaves every existing run unchanged.

1. **Schema** (`feat(db)!`). `position_events.contract` and its record field;
   schema revision 15, shared with the
   [strategy version](2026-12-10-strategy-version.md#3-schema) columns in the
   same PR. Always NULL until PR 3. Risk: a schema change, so an
   independent review; applying the migration to a production database is a
   deployment step that needs the maintainer's approval.
2. **Schedule and helpers** (`feat(config)`). The TAIFEX index futures schedule
   on the product, and the splice and adjustment functions, with no `roll` key
   yet: nothing in a run changes, and data preparation can start. Risk: low.
3. **Backtest and sim roll** (`feat(engine)`). The `roll` key and its
   validation (§1), backtest and sim validation of both columns, §4,
   `exit_before_roll` without rolled symbols, the sim halts, the forward-walk
   rule of §6, the tests above, and the guides (instruments and futures,
   backtest data contract, order contracts) and architecture pages. Risk: high,
   since it changes what the engine writes and adds sim halts; two independent
   reviewers.
4. **Live roll, later.** When a rolled strategy graduates to live, after the
   open questions above are answered; it sends real orders, so two independent
   reviewers, and its first live deployment is the maintainer's.

A sim of a rolled strategy needs, after PR 3, a data route that returns the
spliced series; the route is the caller's, built on PR 2's splice function.

### Not now

- A schedule for another product or rank, or a liquidity schedule.
- A calendar-spread order (with the live roll).
- A reference Shioaji data route for rolled series.
- A whole-holding view across rolls: one trade, lifecycle and holding age from
  the first entry to the last exit. Roll trades carry reason `roll`, so a report
  can join them when a study needs it.

## Alternatives considered (not adopted)

- **Leave the roll to the strategy**, as LEAN, NautilusTrader, Zipline and
  backtrader do. It is what librae has now, and its failure modes (the spread as
  P&L, one-sided costs, different behaviour per mode) are what the issue asks to
  remove.
- **Roll wherever the data switches.** A venue alias switches inside the
  settlement session at a time bars do not show; live would need the next bar's
  contract from the provider; and the modes could not be checked against one
  rule.
- **Roll at the settlement session's first open.** Both months still trade
  then, but a roll that fails would leave until 13:30 to recover before cash
  settlement, and the legs would trade in the expiring month's last session.
- **Mark positions from per-contract bars** (positions per contract, as in
  LEAN). Every held contract's bars would be needed in every mode and positions
  would be keyed by contract, a larger change than requiring the symbol's bars
  to follow the schedule.
- **One roll event keeping the original basis.** Equity would be the same, but
  the ledger's entry price would never match a broker's average price, so live
  reconciliation would halt, and per-contract realized P&L would be lost.
- **One trade per holding across rolls.** It needs roll-specific rules in every
  consumer of position events (P&L and costs carried to later exits, the entry
  notional anchored to the first entry, excursions and forward paths adjusted to
  the entry contract, trade counts and lifecycles that skip roll legs), each a
  place to double-count. Per-leg trades already give the right P&L and equity,
  and match what a broker statement shows.
- **Translate priced intents by the spread.** Backtest and sim could, but live
  would have to rewrite a checkpointed order request with a spread known only
  after the roll's fills, on the order path.
- **Retry a failed live leg.** Retrying an order whose state is unknown risks a
  double fill; a halt leaves a consistent book and a person deciding.

## Consequences

- Nothing changes for a run that does not set `roll`, apart from the database
  migration every deployment applies.
- A rolled symbol needs per-contract bars; no vendor's continuous series is used
  as-is.
- Trade statistics of a rolled symbol include one roll trade per contract month
  held, and a strategy's holding age restarts at each roll; reports filter roll
  trades by reason.
- A roll costs two legs per contract month, on the session before settlement.
- A rolled strategy runs in backtest and sim only, until the live roll is built.

## Decision needed from the maintainer

Which store serves per-contract bars to sims of a rolled symbol: a market data
store the deployment already runs, through the run's caller-owned data route,
or Shioaji's dated-contract K bars, through a reference route in librae.
Recommended: the deployment's own store, through the caller's route, built with
the splice function. Its daily per-contract bars cover the warm-up history a
strategy needs, whereas whether Shioaji serves bars of expired months is
unverified. A reference Shioaji route can follow when an intraday rolled
strategy needs it.

## Sources

Read in the original when this record was written; engine source at each
project's default branch.

1. TAIFEX, 盤後交易介紹 (after-hours trading introduction),
   https://www.taifex.com.tw/cht/4/aHIntroduction
2. QuantConnect LEAN documentation, Futures universes,
   https://www.quantconnect.com/docs/v2/writing-algorithms/universes/futures
3. QuantConnect LEAN documentation, Futures requesting data: universes,
   https://www.quantconnect.com/docs/v2/writing-algorithms/securities/asset-classes/futures/requesting-data/universes
4. QuantConnect LEAN documentation, Futures handling data,
   https://www.quantconnect.com/docs/v2/writing-algorithms/securities/asset-classes/futures/handling-data
5. LEAN, `Common/Global.cs` (`DataMappingMode`, `DataNormalizationMode`),
   https://github.com/QuantConnect/Lean
6. LEAN, `Engine/DataFeeds/Enumerators/PriceScaleFactorEnumerator.cs`,
   https://github.com/QuantConnect/Lean
7. Zipline (zipline-reloaded), `src/zipline/algorithm.py`
   (`continuous_future`), https://github.com/stefan-jansen/zipline-reloaded
8. Zipline (zipline-reloaded), `src/zipline/assets/roll_finder.py`,
   https://github.com/stefan-jansen/zipline-reloaded
9. Zipline (zipline-reloaded), `src/zipline/data/history_loader.py`
   (`ContinuousFutureAdjustmentReader`),
   https://github.com/stefan-jansen/zipline-reloaded
10. NautilusTrader, `docs/concepts/continuous_futures.md`,
    https://github.com/nautechsystems/nautilus_trader
11. backtrader, `backtrader/feeds/rollover.py`,
    https://github.com/mementum/backtrader

Not obtained (待取得): TAIFEX trade data on the expiring month's book in its last
session and at the night session's open; Shioaji documentation of
calendar-spread orders, of resolving a product and month to a contract, and of
K bars for expired contracts.
