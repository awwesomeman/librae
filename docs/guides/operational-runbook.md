# Operational runbook

Operational procedures for the "Live broker" promotion stage in the
[strategy readiness checklist](strategy-readiness.md): a named operator,
alerting, and a rehearsed kill/recovery procedure, before any strategy is
promoted to live capital. Rehearse each procedure below before relying on it
and keep the dated outcome with the strategy release, as the checklist
requires; this guide holds the procedures, not the log. `deploy/`'s
Docker/Compose surface is documented separately in
[Optional infrastructure](optional-infrastructure.md); this guide is the
operational procedures layered on top of it, not a restatement of it.

## Contents

- [Operator and escalation](#operator-and-escalation)
- [Secrets handling and rotation](#secrets-handling-and-rotation)
- [Alert delivery](#alert-delivery)
- [Kill-switch rehearsal](#kill-switch-rehearsal)
- [Halting a deployed run](#halting-a-deployed-run)
- [Halt not persisted](#halt-not-persisted)
- [Operator flatten](#operator-flatten)
- [Pausing entries](#pausing-entries)
- [Unclosable remainders](#unclosable-remainders)
- [Expired contracts in a simulation](#expired-contracts-in-a-simulation)
- [Rolled positions in a live run](#rolled-positions-in-a-live-run)
- [DB backup and restore](#db-backup-and-restore)
- [Restart recovery](#restart-recovery)

## Operator and escalation

| | |
|---|---|
| Named operator | Jason Pan (repository owner) |
| Escalation path | Single-operator deployment — there is no second responder. If the operator cannot act within the alert's implied urgency (see below), the fail-safe response is: `LiveTrader.halt(reason)`, or `./deploy/trade.sh halt <deployment_id>` for a deployed run (see [Halting a deployed run](#halting-a-deployed-run)) (or kill the process — live mode's durable engine state makes that safe, see [Restart recovery](#restart-recovery), unless the halt alert says it was not persisted, see [Halt not persisted](#halt-not-persisted); a restart rebuilds the strategy object from its defaults, so only engine-owned state returns), then contact the broker's support line directly for any order that halt could not resolve. |
| Reachability | Telegram (bot configured under [Alert delivery](#alert-delivery)) is the paging channel. No on-call rotation exists; do not run live capital during a period the operator cannot monitor Telegram. |

This is intentionally minimal because it is a single-person deployment. If a
second operator is ever added, replace this table with a real escalation
chain before that changes.

## Secrets handling and rotation

Where each variable lives and which files sync is documented once in
[Getting started → Environment variables](../getting-started.md#environment-variables);
the per-variable authority is `librae/config/env.py`. Nothing under
`.env.secrets`, `.credentials/`, or `.secrets/` ever propagates between
machines.

Rotation procedure (any credential class):

1. Generate the new credential at the provider (exchange API key page,
   Postgres `ALTER ROLE ... PASSWORD`, BotFather `/revoke` + new token).
2. Update the value on every machine that holds it — secrets never
   propagate. Edit `.env.secrets`, `.credentials/*.env`, or `.secrets/`
   directly on each host over SSH; on the build machine, `librae doctor`
   confirms the connection strings still agree with the new password.
3. Restart the affected deployment (`deploy/trade.sh restart <deployment_id>`,
   or the `timescaledb` Compose service for DB passwords, and any running
   console when `POSTGRES_CONSOLE_PASSWORD` changed).
4. Revoke the old credential at the provider once the new one is confirmed
   working — do not revoke first, or a mid-rotation restart fails closed
   with no way back in.
5. Broker keys: revoke, don't just rotate silently — a leaked trading key
   with withdrawal permission disabled is still an execution risk.

No fixed rotation schedule exists yet; rotate on suspected exposure (a key
committed to a branch, a laptop reformatted, a departing collaborator) and
whenever a credential's provider forces it.

## Alert delivery

### What is pushed, to whom, how loud

Every notification is one event kind of `EVENTS` in
`librae/live/alerts.py`, which fixes its level, audience and name, so the
same thing always reads the same. The practice follows Google SRE (page only
what needs a person), PagerDuty (severity, a dedup key per alert) and
Alertmanager (grouping, inhibition, a resolved notice); the module docstring
cites them.

| Level | Push | Examples |
|---|---|---|
| 🔴 action | Rings in live; repeats every `REPEAT_INTERVAL` while it lasts; one silent ✅ when it clears, with how long it lasted | Halted, Broker Session Lost, Order Stuck, Reconciliation Drift, Flatten Refused, Waiting or Failed, Poll Failing, Decision Skipped |
| 🟡 notice | Silent, once per problem; its end is not pushed | Stale Data, Fetch Failed, Market Data Not Ready, Entries Paused, Warm-Up Incomplete, Store Write Failing, Funding Not Charged |
| record | Never pushed: only logged | Run Started and Stopped, Catch-Up Bars Skipped, Bar Rejected, Halt Progress |

A simulation never rings: every push is silent. Two audiences:

- **Strategy chat** (the strategy's `telegram.chat_id`, else
  `TELEGRAM_CHAT_ID`; off when the strategy sets `telegram.enabled: false`): each order as it fills (Open, Add, Close with its P&L,
  Reduce), several at once as one message, 🔴 Stopped Trading (the cause, what became of the positions and that an
  operator reset resumes it, one per line; it rings in live but never
  repeats), ✅ Resumed Trading, and the Weekly Summary. All but Stopped
  Trading silent.
- **Ops chat** (`TELEGRAM_OPS_CHAT_ID`, else the strategy chat while it is
  on): every operational alert.

A run notifies whenever `TELEGRAM_BOT_TOKEN` and one of those chats are set;
the strategy's `telegram:` block can turn off only its own chat.

Each message is Telegram HTML: a bold title and one expandable quote of
`Label: value` lines, nothing else. The title is `{mark} {Event} · {key
result}`, the key result being a short label each fire site gives (`TXFR1
order timeout`, `cash off 1.50%`), the symbol when it gives none. A fill reads
as an order instead: `Open Long 1 MXFR1 @ 38,625`, with `Add`, `Close` or
`Reduce` for the others. The quote starts with `Strategy` and `Mode`, then the
event's facts: a trade's `Notional`, a close's `P&L`, `Open price` and `Held`;
an alert's `Action` and `Reason` (cut at 300 characters, at the end), on a
repeat `Ongoing` and `Seen`; and, on the ops chat, the broker `Account`
for the events about the broker (several strategies can share one account).
A resolution reads `✅ {Event} resolved · after 1h 12m` with `Seen`.
Values are escaped, so error text cannot break the markup. Money shows at
most two decimals, quantities and prices up to eight, none trailing. A group is titled `N alerts`, `N updates` or
`N trades filled`, its quote one line per item (`🔴 Halted · TXFR1 order
timeout`, a close with its P&L).
A halt, a skipped exit, a failed
order group and an unfunded entry lead their reason with the specific cause,
the names the tables below use (`Halted` — `Order Status Unavailable: …`).

Only three marks exist: 🔴 needs action, 🟡 notice, ✅ resolved. Trades,
fills and summaries carry none, so 🔴 never reads as a loss; P&L is a signed
number.

- **Dedup**: an alert is one problem per strategy, account, event, symbol
  and, for an order, its client order id. A condition pushes when it opens or
  its cause changes; a one-off event, such as Exit Skipped, each time.
- **Grouping**: one sender thread delivers, so a slow or failing Telegram
  never holds up trading. A lone push goes out at once; pushes for one
  audience that queue up meanwhile, in a burst or behind a slow send, go out
  as one message, ringing if any of them does. There is no time window.
  While the sender is behind, at most `OUTBOX_SIZE` pushes wait and the
  oldest are dropped and counted.
  Shutdown, once the account is released, sends what is queued as one
  message per audience and waits a few seconds; what is still unsent then
  is dropped and logged. A start that fails before running waits the same
  way, so **Startup Failed** goes out.
- **Inhibition**: while the account is halted or its broker session is
  lost, data and fetch notices are not pushed.
- **Weekly summary** (strategy chat only): Saturday 09:00 in `NOTIFY_TZ` (an IANA name, UTC when unset;
  every time shown is local to it, with no zone label), on the first poll cycle at or after it. The title is the
  realized P&L of the week; its fields are the entries and exits, equity and positions. The ops chat has no
  routine summary: a problem is pushed when it opens, and a 🔴 one repeats until it clears. Trade counts and
  P&L are the process's own, so the first summary after a restart covers only the time since it. A process
  that is stopped across Saturday 09:00 skips that week's summary: the next window starts at the following
  Saturday after the restart.

`deploy/trade.sh` passes `TELEGRAM_CHAT_ID`, `TELEGRAM_OPS_CHAT_ID` and
`NOTIFY_TZ` from the host `.env` into the container; unset, each takes the
default above.

### Rehearsal

**Rehearsal script:** `scripts/rehearse_alerts.py`. With no arguments it
prints one message per event kind, a grouped burst, a resolution and the
weekly summary, as Telegram shows them and marked ringing or silent; `--live`
renders them as a live run, and `--send` also pushes them to the configured
chats. `--scenario` instead drives a real `LiveTrader` (mode=sim, no broker
or DB required) through the production staleness and poll-error paths, plus
`librae.orchestration.live`'s DB-write-failure wrapper, with a real
`TelegramAdapter`, so the alert is an actual message in the configured chat —
not a mocked assertion.

```bash
uv run python scripts/rehearse_alerts.py                      # print every kind
uv run python scripts/rehearse_alerts.py --live --send        # push them as live
uv run python scripts/rehearse_alerts.py --scenario all       # all 3 scenarios
uv run python scripts/rehearse_alerts.py --scenario stale-data
uv run python scripts/rehearse_alerts.py --scenario poll-error
uv run python scripts/rehearse_alerts.py --scenario db-write
```

Sending requires `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID` in `.env`. For each
message, confirm in the actual Telegram chat: it arrived in the right chat,
rang or stayed silent as marked, the event name matches, and the operator
would understand what to do from the message alone.

Not covered by the script (exercise separately once a broker sandbox
session is running): a broker-failure alert, which fires through the
poll-error path below when `order_adapter` calls raise — see
[Kill-switch rehearsal](#kill-switch-rehearsal) for a session that exercises
real broker calls.

Poll cycle alerts (rules in
[Engine usage → persistent poll errors](engine-usage/execution-and-risk.md#execution-policy-risk-controls-and-portfolio-diagnostics)):

| Alert or cause | Meaning | Action |
|---|---|---|
| Poll Failing | Three cycles in a row failed, the message naming the last error: an outage (the venue or the state store gave no answer, such as an order status read that timed out), or any failure on a halted account. Each poll retries; not halted by this. While an order status read fails, the drawdown check waits with it, until Order Status Unavailable halts; in live a state store outage does not hold it, and a halt still cancels, a breach also closes, its alert saying `not recorded yet` ([Halt not persisted](#halt-not-persisted)). A simulation's waits for the store, then checks each bar it missed. Resolves with a ✅ at the next clean cycle | Restore the store or check the venue, and watch the book if it lasts; nothing to do once it recovers |
| Persistent Poll Error | Three cycles failed with an error that is not an outage, with no clean cycle between, such as a decision preflight refuses, a strategy or feature that raises, or an order status read the venue refused. Halted, tracked orders cancelled; the message names the last error | Fix what the error names, then `reset_halt()`. A sim redeployed with the fix keeps its positions and stays halted (**Halt Carried Over**) until then |
| Order Status Unavailable | A tracked order's status reads kept failing, with no answer between, for as long as Periodic Reconciliation Unavailable (below) lets reconciliation go unanswered; the message names the order and the last error. The book had no drawdown check all that time. Halted; the order's cancel goes by its order id, and one the venue does not confirm is sent again each cycle and alerts Order Stuck | Check the venue and the API key: a revoked key or a lost IP whitelist can read as an outage. Once the log records Halt Cancellation Completed, check the order and positions at the broker, then `reset_halt()` without delay: the drawdown check stays off until then |

Order Status Unavailable halts rather than alerting on, for two reasons. An
account with no working order halts after the same unanswered span, so a
resting order must not stretch the time the book goes unverified and without
the drawdown check. And ccxt raises some refusals no retry clears as outages,
such as Binance's `-2015` (invalid key, IP or permissions) once a session has
authenticated (ccxt 4.5.66 `binance.handle_errors`), which nothing in the
error tells from a passing outage. The cost is the one reconciliation already
accepts: after a real outage that long, the drawdown check stays off until
`reset_halt()`.

Periodic reconciliation alerts (thresholds and rules in
[Engine usage → Reconciliation](engine-usage/live-operations.md#reconciliation-live-only)):

| Alert or cause | Meaning | Action |
|---|---|---|
| Reconciliation Skipped | Many recent rounds got no venue answer, in a row or intermittently; trading continues with thinner verification, except right after `reset_halt()`, when new decisions wait for an answered round. It resolves once skipped rounds fall back to a few of the recent ones | Check venue status and connectivity; nothing to do if it recovers |
| Periodic Reconciliation Unavailable | The venue missed too many rounds in a row; halted | Once it answers, check positions and orders at the broker, then `reset_halt()` |
| Periodic Reconciliation Failed, Periodic Position Reconciliation Mismatch | An unclassified read error (auth, permission, bad response) or a broker/local disagreement; halted at once | Find the cause before `reset_halt()` |

Order placement alerts (rules in
[Engine usage → order lifecycle](engine-usage/order-contracts.md#related-multi-leg-order-contract)):

| Alert or cause | Meaning | Action |
|---|---|---|
| Order Rejected | The venue refused the order, with its reason after `venue:`, or reported it rejected. Nothing rests at the venue for it. Halted for an ungrouped order or an account-level refusal (credentials, permissions, clock); otherwise only its group was cancelled, and a target rebalance stopped until the next bar's decision. A target rebalance leg that fails unfilled when its symbol's leg also did on the previous target rebalance, with no fill since, halts instead, and the alert says so; so does one ending as Order Cancelled or Order Timeout. An alert that says `not recorded yet (<error>)` met a state store outage: the stop, and the group's unsent legs it dropped, hold in the process and Poll Failing follows while the store is down. Pushed as Halted, or as Order Group Failed when only its group was cancelled. A failed flatten or drawdown exit alerts as Exit Skipped, caused by Close Rejected or Close Cancelled, instead (see [Unclosable remainders](#unclosable-remainders)) | Fix what the reason names, then `reset_halt()` if halted; after a repeated rebalance leg failure the next decision sends the leg again, so fix its cause first. For a store outage, restore the store; a restart before it recovers may send the leg once more |
| Ambiguous Order Placement | Placement failed with an error the adapter could not classify and the client-id lookup found nothing: the order may still exist at the venue; halted. The error is in the order's `broker_orders.error` | Check the broker's order history for the client order id. `reset_halt()` refuses (`unresolved_broker_orders`) until the engine resolves the order |
| Entry Behind Unfilled Close | An entry to open a position was next in the queue while the ledger still held that symbol: the close queued ahead of it, as a [reversal](engine-usage/order-contracts.md#reversing-a-position)'s, ended without filling in full. A close of a grouped position fails only its group, so this is the alert that names it. Halted before the entry went out; the entry is dropped | Check how the close ended in the broker's order history, then `reset_halt()`; the next decision plans from the book as it stands |
| Post-fill Risk Breach | A confirmed entry fill, from a status read or a cancel's answer, took the account past `max_position_weight` or the gross or net exposure limit (the message names the limit and the order); halted, every tracked order cancelled. It takes precedence over Order Rejected, Order Cancelled or Order Timeout for that order | Find why the fill exceeded what was sized, such as a fill on a cancel that arrived late, then `reset_halt()` |
| Order Report Not Applied | The venue's status answer for the named order does not match what the engine tracks, or the executor could not read it (the message says how). The order stays tracked and under its timeout, if one is set, which cancels it; without one the strategy stays blocked behind it. Not halted. Repeats as a [lasting problem](#lasting-problems); the cases met while cancelling are under [Halt not persisted](#halt-not-persisted) | Compare that order and its position at the broker with the ledger, and fix the adapter or venue cause |
| Order Stuck | The named order is still tracked with nothing ending it, and no strategy decision runs while it is. One of: the venue has not confirmed a cancel the engine sent, a cycle after the one that first found it so, and the message says what the venue last answered or which status read and cancel failed; the venue has not finished a cancel it started itself, past the order's timeout or, with none, a bar after placement; or the order is still working a bar after placement with no `live_order_timeout_seconds`. Not halted: the engine keeps waiting, and resends its own cancel each cycle unless the venue reports it pending. Repeats as a [lasting problem](#lasting-problems) | Check the order at the venue: whether it is still working, and whether the venue answers for it at all. Cancel it there if it must not fill, or `halt()` to stop the account. An order without a timeout may rest by design, such as a `gtc` limit; set `live_order_timeout_seconds` if the strategy should not wait on one |
| Entry Not Funded: Insufficient Free Balance, Free Balance Unavailable, Unpriced Entry | An entry, or a whole group with an entry leg, was not submitted: the broker's free balance was below its requirement, could not be read, or the requirement could not be priced (the alert names the amounts or the error). The other queued orders still went out, and a target rebalance stopped until the next bar's decision; not halted. The alert repeats for a cause and symbol only after a check for that symbol passes or `reset_halt()`; every refusal is still a `decision_skipped` event | Restore the balance, or stop flat and start from the broker balance (see the `reset_halt()` step of [Kill-switch rehearsal](#kill-switch-rehearsal)); for an unreadable balance or price, fix what the error names. A rotation refused for want of cash its own exit would free must list that exit first |

### Market data stalls

A feed that stops advancing alerts; only an adapter that reports its
session lost restarts the run (rules in
[Engine usage → data readiness](engine-usage/live-operations.md#data-readiness-and-staleness-live-and-sim)):

| Alert or cause | Meaning | Action |
|---|---|---|
| Stale Data | The symbol's next bar is overdue against its calendar plus the publication grace; its frames are skipped, and a `market_data_stale` runtime event is recorded | Check the feed; nothing to do if it recovers. If it stays stale with the market open, restart the deployment |
| Fetch Failed | Three fetches failed since an answer not judged stale; a stale answer between them does not reset the count | Check the venue or the adapter's session |
| Decision Bar Missing | The bar an `execution.decide_at` decision reads had not arrived by the staleness grace past its time; the strategy decided on the bars before it. Past that grace a live run skips the time instead (Decision Skipped) | Check the feed, as for Stale Data |
| Decision Skipped | An `execution.decide_at` decision did not trade, so the position may differ from the strategy's intent until its next decision time: its session closed before it could be executed, so it was cancelled rather than filled in the next session; a live run reached the time more than the grace after it (down, halted, behind working orders, or its feed failing); or the bars cannot decide at that time (an unusual session). Each is a `decision_skipped` event, reason `decision_session_closed`, `decision_time_missed` or `decision_time_invalid`. It also names queued entries that were dropped unsent: by a start, reason `planned_before_restart`, or by a running process after a state store outage held them back until a newer bar had closed, reason `held_by_store_outage`. A reversal's entry whose close went out before it is one; the strategy is not asked again on that bar | Check the position against what the strategy meant to hold, and close or open it at the broker if it must not wait for the next decision time. For an invalid time, check `decide_at` against that session's hours |
| Broker Session Lost | The adapter reported its session gone for good. A pending flatten became a halt, saying so, and pending halts were applied. The process exits without a clean stop, and the container's `--restart unless-stopped` starts a new one, which logs in again and recovers state ([Restart recovery](#restart-recovery)). If the message says the checkpoint is not written, the exit waits for the store up to the time it names; `exiting anyway` lists the orders the checkpoint lacks. A Shioaji session that ends under the run (a logout, an expired token) raises `AuthError` from every call, and the next poll in session or shortly before it opens, or at any hour the next broker read or order preparation, ends the run with this alert. Until `_SESSION_LOST_AFTER_NS` (`librae/brokers/shioaji_stream.py`) after the login the reads count as unanswered instead (Reconciliation Skipped, Poll Failing), so a session that dies again soon after each login restarts the run about that often, at any hour and until the cause is fixed, each restart alerting | None if the data resumes after the restart. Coming again every few minutes means the new login does not bring the session back: check the broker and the account's login. A new process that fails at login alerts **Startup Failed**, naming the adapter's error, and while each restart fails the same way, again once per `REPEAT_INTERVAL`; `trade.sh inspect` then shows `phase=failed` and a rising `restart_count`. After a flatten became a halt, review the book and `reset_halt()`. After `exiting anyway`, check the listed orders at the broker against the restored state ([Halt not persisted](#halt-not-persisted)) |

### Lasting problems

**Order Report Not Applied**, **Order Stuck**, **Flatten Waiting** and
**Bar Rejected** (a record, never pushed) report a problem met again every
cycle or bar. Each alerts when the problem appears or changes, a return to an
earlier state included; then, as every 🔴 action does, once per
`REPEAT_INTERVAL` (`librae/live/persistent_alerts.py`) while it lasts, adding
how long and how many times it was seen; then once as ✅ `… resolved` when it
ends. A problem that clears and comes back within `REPEAT_INTERVAL` is the
same one, so one that comes and goes alerts no faster than one that stays:

- Order Report Not Applied: the same while the order's mismatch is; what
  became of its cancel, a venue error included, changes only the message.
  It ends once every answer about that order has applied for
  `REPEAT_INTERVAL`, or when the order ends after its answers applied again.
  An answer that applies in the cycle another failed, such as the cancel a
  timeout or a halt sends after an unappliable read, does not count: an order
  that ends that way is not resolved, since fills that read carried may be
  missing. A single unreadable answer, such as a fill whose fee the venue
  has not reported yet, alerts at once and resolves once the order ends, or
  an hour after its answers apply again.
- Order Stuck: the same while its cause is, one of the three in its table
  row; what the venue answers or which error it met changes only the
  message. It ends when the order ends.
- Flatten Waiting: the same while the orders and statuses it lists
  are. It ends when the flatten goes ahead; a refused flatten says so
  instead.
- Bar Rejected: one problem per subscription, whichever bar was
  refused. It ends once that subscription's bars have been stored for
  `REPEAT_INTERVAL`.

## Kill-switch rehearsal

**Rehearsal script:** `scripts/rehearse_kill_switch.py` — builds a real
`LiveTrader` via `librae.orchestration.live.build_live_trader()` against
Binance sandbox (Demo Trading, `mode=live`), places one small deep-limit buy
order (far enough below market it will not fill during the rehearsal), then
calls the operator controls from
[Optional infrastructure](optional-infrastructure.md#deployment-examples):

```bash
uv run python scripts/rehearse_kill_switch.py
uv run python scripts/rehearse_kill_switch.py --quantity 0.01 --run-seconds 75
```

`--run-seconds` defaults to 75 (comfortably over 60): on `timeframe=M1` a new
completed bar — the event that makes the strategy place its order — can be
up to a minute away depending on where in the current minute the run
starts.

The script refuses to run unless `BINANCE_SANDBOX=true` — it will not touch
a mainnet account. It rehearses against `ETHUSDT`, not `BTCUSDT`; see the
first lesson below for why. If the sandbox account has a non-zero balance
in that symbol already (from earlier testing), pass `--seed-reviewed-state`
to seed a checkpoint matching the account's actual broker state instead of
fighting the exchange to reach literal zero.

Procedure it exercises:

1. `trader.halt("kill-switch rehearsal")` — fails closed immediately and
   cancels tracked broker orders.
2. Operator confirms in the Binance UI that no unexpected position/order
   remains (manual step — the script pauses for this).
3. `trader.reset_halt()` — only after step 2. It refuses while any tracked
   order is unresolved, while an open position has no valuation mark, or
   while that mark is stale; the error names the cause and the next action.
   These are guard rails, not bugs. The next cycle then reconciles with the
   broker before any new decision: a mismatch or orphan order halts again
   with its usual alert, and an unanswered venue holds decisions: skipped
   rounds are logged, then alerted and bounded as in the periodic
   reconciliation alerts above. Until that round matches, marks and the
   max-drawdown circuit are paused, so watch the book manually.
   The round gates on positions and open orders only. Cash moved while
   halted (a withdrawal, say) raises at most Cash Reconciliation Drift, once
   beyond its tolerance, and the local ledger is never overwritten from the broker, so sizing keeps using
   the old cash. Entries are capped by the broker's free balance, though: an
   entry it cannot fund is withheld whole and alerts Insufficient Free
   Balance, while exits still go out. Restore the balance before `reset_halt()`, or stop flat and
   start a new checkpoint with `account.initial_cash` set to the broker
   balance (see
   [Development checkpoint compatibility](optional-infrastructure.md#development-checkpoint-compatibility)).

`trader.halt_reset_readiness()` answers the same question without raising, so
an operator or a health check can see what is blocking before attempting a
reset. It does raise while `run()` does not hold the account: in live mode
until it has taken its leases, and after it stops. It reports one of
`halt_not_persisted` (see
[Halt not persisted](#halt-not-persisted)), `unresolved_broker_orders`,
`missing_valuation_mark` or `stale_valuation_mark`, the symbols responsible,
and what to do next. A refused reset is also recorded as a `decision_skipped`
runtime event with reason `halt_reset_blocked`; every halt alert and applied
reset is recorded too, as `halted` and `halt_reset`. The console's
Runtime events page lists them per run. One recorded during a database outage
is written once the store recovers; if the process stops first, its shutdown
log names it as dropped, and after a crash only the container log and alert
record it, even when the run restores halted.

A missing mark clears itself: the engine establishes marks from completed
bars, so a restored non-flat account becomes resettable once its symbols
produce one, with no operator input. A stale mark does not — it means the feed
stopped, and freshness is judged per subscription against its own calendar,
the same rule the runtime uses for market data. A flat account has nothing to
revalue and can reset immediately.

**Lessons the rehearsal surfaced**, worth knowing before running it:

- **CCXT spot balances carry no average price.** Reconciliation treats a
  missing `avg_price` as unknown and compares size and side only; a
  malformed value that is present still raises. First-run bootstrap halts on
  any non-flat snapshot regardless of cost basis, since adopting spot
  inventory with no known entry price cannot seed cash or PnL. That is why
  the script rehearses `ETHUSDT` on an account that may hold dust, and why
  `--seed-reviewed-state` exists.
- **Binance limits `newClientOrderId` to 36 characters.** An engine id fits:
  `BTCUSDT-o0-` and 16 random characters, where the letter is the effect
  (`o`pen, `a`dd, `r`educe, `c`lose) and the number the order's place in its
  plan.
- **A deep limit must stay inside the venue's price filter.** Binance's
  `PERCENT_PRICE_BY_SIDE` rejects a bid below `0.5x` the recent average
  price, so the script bids at `0.6x`. A definite refusal like this one
  (ccxt raises `InvalidOrder`) alerts as **Order Rejected** with the venue's
  reason and leaves nothing unresolved; only an unclassified failure takes
  the ambiguous path, where `reset_halt()` refuses until the engine resolves
  the order.
- **`reset_halt()` before the first bar has no mark to value.** It refuses
  with a named cause and a next action instead of raising from valuation;
  `halt_reset_readiness()` reports the same answer, and a stale mark blocks
  reset too.

## Halting a deployed run

`./deploy/trade.sh halt <deployment_id>` halts a running deployment without
stopping it. It sends SIGUSR1, which the engine records as a halt request
([engine behavior](engine-usage/execution-and-risk.md#execution-policy-risk-controls-and-portfolio-diagnostics)).

- It refuses a deployment that is not ready or not managed, and signals
  nothing: the engine installs its handlers before it reports ready, and a
  container that restarted on its own stays not ready until its new process
  reports ready ([readiness](optional-infrastructure.md#reference-vm-flow)).
  Retry once `trade.sh inspect` reports `phase=running`; stopping instead
  would leave resting orders working.
- The engine wakes from its sleep between poll cycles and applies it at
  once. A cycle already running finishes first, so the wait is that cycle's
  broker and market-data calls, not the poll interval. Confirm with the
  **Halted** alert caused by **Manual Halt** (reason `SIGUSR1 operator halt`)
  or `docker logs`.
- The engine writes the request to the halt file as soon as the signal
  reaches it, so a container that restarts before that alert comes up halted
  (**Halt Restored**). `halt` succeeds only once that file exists, waiting up
  to `TRADE_HALT_TIMEOUT_SECONDS`; otherwise, or when it cannot look the file
  up after signalling, it exits non-zero. If the engine could not write the
  file (the container log says `Halt file ... not written`, or the halt alert
  says `halt file not written`), halting again only times out again: follow
  the `halt file not written` row of [Halt not persisted](#halt-not-persisted),
  which also covers `halt not persisted`. Otherwise run `halt` again once
  `inspect` reports `phase=running`.
- A sim deployment has no halt file: `halt` returns once the signal is sent,
  and a restart before the **Manual Halt** alert drops the request, so run
  `halt` again then.
- The halt cancels tracked broker orders and drops pending decisions. A
  cancellation the venue has not confirmed stays tracked and is retried each
  cycle; check the venue for anything still resting.
- On an account already halted, say by a drawdown breach, it cancels
  nothing: the flatten's exits keep working, and the log line
  `Halt Progress: Manual Halt: …` says how many; nothing is pushed.
- `trade.sh stop` is not a halt: the process exits without cancelling resting
  orders, and the checkpoint keeps tracking them for the next start.
- The halt persists across `trade.sh restart`, and across a `trade.sh
  start` that replaces the container, even before the state store records
  it ([Halt not persisted](#halt-not-persisted)); resume as below.
- A new image does not lift a sim's halt. The new run continues the old one's
  account and starts with a **Halted** alert caused by **Halt Carried Over**,
  which names the run that was halted before this start and the positions kept.
  Review that run's own halt alert, then resume as below. The new run
  announces it once; a restart on the same image does not repeat it.

To resume after the review in [Kill-switch rehearsal](#kill-switch-rehearsal),
run `./deploy/trade.sh reset <deployment_id>`. It sends SIGUSR2, which the
engine records as a request to `reset_halt()`
([engine behavior](engine-usage/execution-and-risk.md#execution-policy-risk-controls-and-portfolio-diagnostics)),
and refuses a deployment that is not ready or not managed as `halt` does. A
signal carries no answer back, so the outcome arrives as an alert:

| Alert | Meaning | Action |
|---|---|---|
| ✅ Halted resolved, and ✅ Resumed Trading in the strategy chat | Reset; the next cycle reconciles with the broker before any new decision, as in the `reset_halt()` step of [Kill-switch rehearsal](#kill-switch-rehearsal). A pause stays in place ([Pausing entries](#pausing-entries)) | Watch for reconciliation alerts. A **Store Write Failing** alert saying `halt reset checkpoint not written` means the reset holds only in this process and a restart resumes halted: restore the state store |
| Halt Reset Refused | Nothing changed; the message names why ([causes](engine-usage/execution-and-risk.md#execution-policy-risk-controls-and-portfolio-diagnostics)). A readiness reason comes with its required action | Act on the cause, then run `reset` again |

Until one of them arrives, the request lives only in the running process, as
for `halt`. If the container restarts first, the new runner never saw it and
restarts halted; run `reset` again once `inspect` reports `phase=running`.

## Halt not persisted

A halt whose checkpoint write fails is still applied in memory
([engine behavior](engine-usage/execution-and-risk.md#execution-policy-risk-controls-and-portfolio-diagnostics)).
A live halt is first written to the halt file, which `trade.sh` keeps on the
named volume `quant_<deployment_id>_halt`; until the checkpoint records the
halt, that file keeps a restart halted.

**Halt Persisted**, **Halt Cancellation Owed** and **Halt Cancellation
Completed**, and a **Manual Halt** of an account already halted, are steps of
a halt already alerted: they are logged as `Halt Progress: <step>: …` and
not pushed. A **Halted** alert's reason leads with
its cause, such as **Halt Restored** or **Max Drawdown Breach**.

| Alert or log line | Meaning | Action |
|---|---|---|
| Any halt alert that says `halt not persisted (<error>)`; a flatten's alert may also say `exit submission failed` | Halted in memory and in the halt file; the state store refused the checkpoint with an error that is not an outage. The halt has cancelled nothing yet, and a flatten that says `exit submission failed` submitted nothing. Every later cycle retries the checkpoint and does nothing else until it succeeds, so a Poll Failing alert follows if the failure lasts; `halt()` raises the same error until then | Keep the process running and restore the state store. Orders resting at the venue keep working meanwhile: cancel at the venue anything that must not fill |
| Any halt alert that says `not recorded yet (<error>)` | The state store is down, but the halt went ahead: its cancels went out, and for a **Max Drawdown Breach** or **Operator Flatten** its exits too, their rows held in memory. Halted in memory and in the halt file, so a restart before **Halt Persisted** comes up halted (**Halt Restored**). Each later cycle retries the checkpoint, then goes on with the cancels and exits still owed, so a Poll Failing alert follows while the store is down | Keep the process running and restore the state store; the log then records **Halt Persisted**. After a flatten, do not also close those positions at the venue while it runs: its exits are sized from the ledger and would send a second close, which on a venue without reduce-only orders opens a reverse position (in this codebase the Shioaji adapter sends no reduce-only flag; the crypto adapter sets it on contract markets). If the store stays down, see [Long store outage](#long-store-outage) |
| Any halt alert that says `halt file not written (<error>)` | The halt went ahead, but the halt file does not hold it. If the same alert says `not recorded yet` or `halt not persisted`, the checkpoint does not hold it either, and the alert says what a restart would find: it resumes trading unhalted from the last checkpoint and sends any order still queued in it | Fix the volume the error names (full, read-only, missing). Keep the process running until the log records **Halt Persisted**; if it exits first, keep it stopped and halt it again as the end of this section says |
| Halt Restored | A start found a halt in the halt file that its checkpoint did not hold, so the process exited before **Halt Persisted**, or before applying a halt it was asked for. It recorded the halt and started halted, sending nothing; the message names the halt. It cancels tracked orders as any start into a halt does (below), and a flatten's exits it never recorded read as **Position Reconciliation Mismatch** or **Orphan Broker Orders** | Review as for any halt, then `trade.sh reset`, which is what clears the halt file |
| Halt Persisted (logged) | The retry succeeded; a restart now resumes halted. After `halt not persisted`, the halt's cancellations go out now, and the alert names one that fails (below); a flatten's exits, including ones it could not record before, go out and keep working | Continue the normal halt review; `reset_halt()` stops refusing with `halt_not_persisted` |

A halt alert that says `awaiting cancel confirmation for <orders>` lists the
orders the venue has not yet confirmed ended, whether or not their cancel got
through; they may still fill. A halt alert or Halt Persisted log line that says
`cancelling tracked orders failed (<error>)` is recorded, and its cancellation went on to
every other tracked order, but the one the error names may still be working.
Either way every later cycle retries the cancellation before any other order
work, sending a cancel again unless the venue, in an answer the engine can
read and apply that cycle, reports one the engine sent as pending; a failure
stops the cycle there, so a Poll Failing alert follows if it
persists, except an answer the engine cannot apply, which alerts **Order
Report Not Applied** instead, and an order whose cancel the venue leaves
unconfirmed a cycle later alerts **Order Stuck**. **Halt Cancellation
Completed** follows only once no order is tracked; until then cancel at the
venue anything that must not fill. A repeat halt retries the cancellation:
once a retry runs through with orders still tracked, it logs
`Halt Progress: Manual Halt: … cancellation owed, <N> tracked: <orders>`; while the retry fails, `halt()`
raises that error and a signalled halt shows as a poll-cycle error, or, for an
answer the engine cannot apply, as a log line
`Halt Progress: Manual Halt: … cancellation owed: <error>`. A restart into the halt cancels tracked orders
again unless every one is a recovery exit, and those keep working, even
when the start then fails, such as on a status read, which alerts
**Order Reconciliation Failed** ending `recovery exits: <N> working, <M>
queued unsent`. The start still checks the venue's positions and open orders
after such a failure: **Position Reconciliation Mismatch** or **Orphan Broker
Orders** cancels the exits too, since they were sized from the ledger the
venue disagrees with. If
the venue has not confirmed every cancelled order ended, it logs **Halt
Cancellation Owed** naming them, and **Halt Cancellation Completed** follows
as above; if it has, **Halt Cancellation Completed** comes at once. A
failure while the run starts stops it instead. Find the cause
before `reset_halt()`.

An error that says `broker report not applied` names an order the venue
answered about with something the engine could not match to it. Its cancel
went out anyway if the error ends `cancel sent`, `cancel already sent`,
`cancel sent, its answer not applied (<error>)` or `cancel sent, its answer
not recorded (<error>)`; `cancel not confirmed (<error>)`, the error of that
cancel call or of one earlier in the same cycle, or `no order id to cancel`
mean it may not have. Fills that answer carried may be missing from
the ledger: compare that order and its position at the broker with the
ledger. Met while a running account finishes a cancel, such as a timeout's
after a restart, the same answer halts it, as **Order Reconciliation
Failed**, unless the cancel's own answer applied and ended the order: then
the alert is **Order Report Not Applied** ending `cancel sent`, and the order
ends as any cancel does, one past its timeout as **Order Timeout**. Met by an
operator flatten cancelling working orders, it alerts
**Order Report Not Applied** as a [lasting problem](#lasting-problems); the
flatten sends the cancel again each cycle and goes ahead once the venue
confirms the order ended. It never halts for it, since a halt would refuse
the flatten: if the answer stays unappliable, cancel the order at the venue
and fix the cause.

A process that exits before **Halt Persisted** restarts halted from the halt
file once the store answers (**Halt Restored**). The volume outlives the
container and `trade.sh` never removes it, so the halt holds across
`trade.sh restart` and `trade.sh start` alike; only `trade.sh reset`
(`reset_halt()`) removes the file, and a reset that cannot remove it is
refused with nothing changed. Only when the halt alert also said `halt file
not written` does that restart resume trading unhalted from the last written
checkpoint, sending any order it still queues. Then keep it stopped with
`./deploy/trade.sh stop <deployment_id>` until the volume is fixed; after
starting it, halt it as soon as `trade.sh inspect` reports `phase=running`. A
cycle can run before that halt lands, so if the book must not trade at all,
close its risk at the broker before restarting.

### Long store outage

A process cannot start while the state store is down, and while it runs it
decides nothing. In live its drawdown breaker still acts; a simulation's waits
for the store, then checks each bar it missed. To close the book yourself
instead, or to stop the process before the store returns:

1. `./deploy/trade.sh stop <deployment_id>`. The container runs with
   `--restart unless-stopped`, so a manual stop stays stopped. Stopping
   cancels nothing, and nothing watches the book from here on.
2. At the venue, first cancel every open order on the configured symbols,
   exits the flatten already sent included, and confirm each has ended.
   Then close each position by the size the venue shows, not the ledger's:
   exits that filled have already closed part of it.
3. Start again only once the store answers. The process resumes from the
   last checkpoint written before the outage, finds the venue differing
   from it (**Position Reconciliation Mismatch** or **Orphan Broker
   Orders**), halts and sends nothing. A run that halted in the outage
   starts halted from the halt file (**Halt Restored**); one that did not
   reads an order it tracked and you cancelled as **Order Cancelled**.
4. `reset_halt()` cannot repair that book: the next reconciliation
   mismatches again. Stop flat and start a new checkpoint, keeping the old
   one for audit
   ([Development checkpoint compatibility](optional-infrastructure.md#development-checkpoint-compatibility)).

A process that crashed and restarted on its own after a flatten went ahead
unrecorded starts halted and alerts **Orphan Broker Orders** but does not
cancel that exit, since it does not track it. Cancel it at the venue before closing by hand,
or a later fill on it reverses the position.

The stopped process's lease, a PostgreSQL advisory lock, may stay held until
the server's own keepalive drops its connection, so the start in step 3 can
be refused as owned by another process for a while (inferred from how the
lease is held, not observed).

## Operator flatten

To stop and close every position, call `trader.request_flatten(reason)`
instead of halting and closing at the venue, which desynchronises the
checkpoint. The loop cancels working orders, submits the exits, halts, and
sends a **Halted** alert caused by **Operator Flatten** naming anything that
remains open. An
order that times out, ends at the venue or fills past a risk limit meanwhile
gets no alert of its own; check its `broker_orders` row. While
the venue has not confirmed every cancelled order ended, it resends their
cancels each cycle, except one the venue reports pending after the engine
sent it. A venue that confirms a cancel one cycle later makes one
cycle's wait normal, so from the second cycle it sends **Flatten
Waiting**, a [lasting problem](#lasting-problems), listing them with the
status the venue last gave; if that persists, check the venue and cancel them
there. Exits still resting keep being polled while halted. A halt about one
exit, such as **Ambiguous Order Placement** or **Order Timeout Cancellation
Failed**, cancels only that exit: its alert ends `cancelling that order
only; other recovery exits: <N> working, <M> queued unsent`. Exits go out one
at a time, so the queued ones stay unsent until the venue confirms that exit
ended; its cancel is retried each cycle, and **Order Stuck** names it while
the venue leaves it unconfirmed. One whose
placement the venue never shows blocks them for good: check the broker's
order history for its client order id, as for any **Ambiguous Order
Placement**. Once
`trader.halt_reset_readiness()` is ready, `trader.reset_halt()` resumes. A
request on a halted account is refused with a **Flatten Refused** alert; right after `reset_halt()` it waits until reconciliation has verified
the book. A request pending at a restart is dropped, so request it again. Engine
behavior is in
[engine-usage.md](engine-usage/execution-and-risk.md#execution-policy-risk-controls-and-portfolio-diagnostics).

A **Max Drawdown Breach** alert that says `exits wait on the working orders'
cancellation` met strategy orders still working: it cancelled them and
halted, naming each the venue has not confirmed ended. The exits go out once
it has, after **Halt Cancellation Completed**, and the log line
`Halt Progress: Max Drawdown Breach: …` names what the exits closed and what
remains open, which the first could not know; an exit that fails alerts
**Exit Skipped**, and exits that could not be sent, or positions left open
with nothing working to close them, alert **Flatten Failed**. The wait survives a restart: the restarted run sends the
exits once its startup reconciliation has read the venue's positions and
open orders and found them matching the ledger, and logs
`Halt Progress: Max Drawdown Breach: restarted halted with <positions> open;
its exits go out ...`.
The exits are sized only when sent, so if that reconciliation halts instead,
because a read failed or the venue's book differs (an operator close at the
venue during the downtime, say), the halt's alert ends `the Max Drawdown
Breach exits not yet sent are dropped`, the restart's log line says `its
exits are dropped, not sent`, and nothing goes out: after review, reset and
request the flatten.

## Pausing entries

`trader.pause_entries(reason)` stops new exposure while the strategy keeps
running and managing its exits; `trader.resume_entries()` lifts it. Both are
in-process calls in live mode: the reference runner and `trade.sh` do not
expose them, so the strategy's runner provides the entry point. They are safe
from any thread but not from a signal handler, since they wait for the poll
cycle in progress; `request_halt()` and `request_halt_reset()` are the
signal-safe calls. Like `halt()`, they raise unless `run()` holds the account
([engine behavior](engine-usage/execution-and-risk.md#execution-policy-risk-controls-and-portfolio-diagnostics)).
To start paused, pause before stopping; after a crash or on a first start,
pause from the runner's `on_ready` callback, which runs once `run()` holds
the account and before the first cycle.

Which brake to use:

- **Pause** when broker state is known and the book is sound, but no new risk
  should go on. With positions open, the strategy exits through the engine
  rather than the venue UI, which would desynchronise the checkpoint. An
  **Entries Paused** alert confirms it.
- **Halt** when broker state may be unknown or wrong. A halt freezes
  everything, cancels working exits too, and stops strategy evaluation.
  Ambiguous placements and reconciliation mismatches still halt, paused or not.
- **Flatten** to close every position now ([Operator flatten](#operator-flatten)).

While paused, each order is judged when it is about to be submitted:

- One that opens or adds is dropped, recorded as a `decision_skipped` event
  with reason `entries_paused`. So is a reduce or close that is not opposite
  the held position or exceeds it, which happens when it was sized against an
  entry dropped ahead of it.
- Every other reduce or close goes out, recovery exits included. A flip's
  close goes out and its open is dropped. A target rebalance sends only its
  reductions and never waits on its entries. A reduction the volume limit
  caps carries over to later bars within `max_rebalance_delay_bars`, as
  unpaused, so at the default of 0 it halts the account. Once no reduction
  remains, the rebalance ends for good, recording one `entries_paused` event
  whose `symbols` lists what it would still open or add; resumed before then,
  it carries on in full.
- A group is judged before its first leg goes out: one holding an entry is
  dropped whole, exits included. A close belongs to its position's group, not
  the intent's. A group that has sent a leg finishes, across a restart too.
- An order already at the venue is left to its timeout and time in force, so
  a resting entry placed before the pause can still fill, and the strategy is
  not evaluated while it works. If that is unacceptable, halt: cancelling an
  ungrouped order at the venue halts the account anyway, as Order Cancelled.

The pause survives a restart and is independent of a halt: `reset_halt()`,
and so `trade.sh reset`, leaves it in place, so pausing before the reset
resumes a reviewed account with exits only. A call whose checkpoint write
fails raises: a pause still applies in the process and repeating it retries
the write; a failed resume leaves the process paused. If only an order row
failed after the snapshot landed, though, the store records the resume until
the next checkpoint, so a restart in that window resumes entries.

## Unclosable remainders

An **Exit Skipped** alert caused by **Close Below Venue Minimum** means an
exit was skipped because the adapter refused its size as below the venue's
minimum amount, notional, or lot, or it rounds to zero. Every other order in
that decision, or in the flatten, still went out. The skip is recorded each
time as a `decision_skipped` runtime event with reason
`close_below_venue_minimum`; the alert repeats only when the held quantity
changes or after `reset_halt()`.

The remainder is still held at the venue and stays in the ledger, so
reconciliation keeps matching. Leave it there: it closes once a later fill
grows the position above the minimum. Removing it at the venue instead makes
the next reconciliation halt with a position mismatch.

An **Exit Skipped** alert caused by **Close Without Mark** during a flatten
means that position had no
current valuation mark, so its exit could not be priced and was skipped
(reason `close_without_mark`). It stays open in the ledger; once its feed
produces a bar and the account is reset, request the flatten again.

An **Exit Skipped** alert caused by **Close Rejected** or **Close
Cancelled** during a flatten or
drawdown breach means the broker rejected or cancelled that exit, or it was
cancelled after its timeout; the alert carries the cause, and the other exits
kept working (reason `close_rejected` or `close_cancelled`). A cause that
ends `after a cancel the engine requested` ended in a later cycle, after its
timeout's cancel or that of a halt about that exit, and the alert lists the
orders still tracked; one that ends `while a halt cancelled the account's
orders` went with every other exit, in a halt that found the venue's
positions or open orders differ from the ledger. A cause naming an
account-level refusal (credentials, permissions, clock) was recorded the same
way, not halted on, because the flatten halts the account anyway. The
position stays open in the ledger. Compare it with the venue: a reduce-only
refusal may mean the venue position is already smaller or gone (unverified),
which the verification round after `reset_halt()` would report as a position
mismatch. Otherwise fix what the cause names, reset, and request the flatten
again.

## Expired contracts in a simulation

A simulation neither settles nor rolls a dated contract (one with a
`contract_month`), so a position still held once the contract stops trading
has no bar left to close on. A live run is unaffected: the venue settles it.

| Alert or cause | Meaning | Action |
|---|---|---|
| Contract Bars Ended | A contract whose last trade librae knows (TAIFEX index futures: 13:30 Taipei time on `taifex_final_settlement_day`) is still held, and either its final bar, the one that trade ends, has been processed or that bar has not arrived by its availability plus the publication grace (`STALE_DATA_TOLERANCE_BARS` bars); the message says which. Halted. In the second case the contract's pending `close` intents are kept, and the bar is processed whenever it arrives, so a kept close fills on it; every other pending decision, a `PortfolioWeights` target included, is dropped, as in any halt | If the bar is only late, restore the feed: the kept close fills when it arrives, and once the position is gone, `reset_halt()`. Otherwise the run cannot close the position, and `reset_halt()` refuses (`contract_ended`) while it is held: stop the run, then start it on a contract still trading, a new configuration and so a new checkpoint, or start the same configuration over with `--reset-state`, which deletes its simulation checkpoint and keeps its trade and equity history |
| Contract Bars Overdue | A dated contract whose last trading day librae does not know has had no bar for a whole period after its last, the next session or, for a bar of several sessions, the next such period, past the publication grace. It may have expired, or its feed may have stopped. Not halted; alerts once per newest bar | Check whether the contract still trades. If it has expired, `halt()` and recover as for Contract Bars Ended |

A strategy avoids both by exiting a dated contract so the order fills by
its last bar.

A series the engine rolls (`roll`) holds the contract its schedule names at
the position's entry. Two more halts concern it:

| Alert or cause | Meaning | Action |
|---|---|---|
| Contract Schedule Mismatch | A bar of the series names another contract than its schedule's, or omits, misplaces or zeroes `previous_contract_open`; the message names the bar. Halted, and nothing fills on that bar, so a position held into a switch bar it rejects stays on the expiring contract | Fix the data route, which builds the series with `splice_contract_bars`. With no position left on an expiring contract, `reset_halt()`; otherwise recover as for Roll Incomplete |
| Roll Incomplete | The side the roll's open leg needs is not tradable on the switch bar (`can_buy` or `can_sell` false). Halted before either leg, with the position on the expiring contract | The series now prices the next contract, so nothing fills for the position, which keeps its last mark, and a reset does not roll it: stop the run and start the same configuration over with `--reset-state`, as for Contract Bars Ended |

## Rolled positions in a live run

A live run rolls a `roll` series with two market orders at the switch bar's
start, the close first
([how](engine-usage/instruments-and-futures.md#rolling-a-position-on-the-schedule)).
The expiring contract trades until 13:30 Taipei time on its final settlement
day; a position still held then is settled by the venue, outside the ledger.

| Alert or cause | Meaning | Action |
|---|---|---|
| Roll Incomplete | A roll leg ended in any way but filled (the message names the leg and the venue's answer), the venue prepared a leg for another quantity, the open's free balance was short or unreadable, or a leg found the ledger not as planned. Halted; the message names what the ledger holds: the expiring contract, nothing, or part of the new contract, and every series a roll's filled close left flat (`left flat by a roll whose open has not filled`, which any halt between a roll's legs names) | Compare the ledger with the broker for both contracts, and fix the cause the message names. `reset_halt()` then trades on from what the ledger holds once a reconciliation round matches the book: a position still on the expiring contract rolls, so reset before that contract's last trade, and a series left flat gets its open on the new contract before the strategy decides again. To go flat instead, call `request_flatten()` right after the reset: it waits for the same round and goes out in the poll after it, ahead of the roll, and drops the owed opens. A trade made at the broker by hand leaves the ledger and the broker apart, and the next reconciliation halts: a series left flat and reopened there by hand halts every reset, a flatten after it included, so close it at the broker again first, then reset, which reopens it on the ledger's book, or reset and flatten to keep it flat |
| Roll Skipped While Halted | The account was halted when its roll was due, so the position stayed on the expiring contract; alerts once per contract | Fix the halt's cause, then `reset_halt()` before the contract's last trade, which rolls the position, or flatten after the reset as for Roll Incomplete |
| Contract Schedule Mismatch | A bar is off the schedule, as in a simulation, or a fill of the series is stamped in a session whose contract is not the one the order went to. The ledger takes a position's contract from its fill time, so it would send the position's later orders, a flatten's included, to the wrong contract. Halted | For a bar, as in a simulation. For a fill, compare the adapter's fill times with the venue's; close the position at the broker, then start from a flat book with the adapter fixed |

## DB backup and restore

Backup and restore belong to the deployment that runs the database; Librae
ships no scripts for them. Restore a `pg_dump` into an empty, newly created
database, never in place with `pg_restore --clean`: TimescaleDB rejects the
`ALTER TABLE ONLY ... DROP CONSTRAINT` statements `pg_dump`/`pg_restore`
generate around a hypertable's foreign keys (`ONLY option not supported on
hypertable operations`), even though the same dump replays cleanly into an
empty database. An untested backup is not a disaster-recovery procedure:
restore one into a scratch database before relying on it, and again after
any schema change to `librae/db/timescale_init.sql`.

If a `quant_timescaledb` container's data volume was initialized under an
older checkout's schema, `librae/db/timescale_init.sql` only applies safely
when the database already matches the current revision (see
[Optional infrastructure](optional-infrastructure.md#timescaledb)); drop and
recreate the database against the current schema first rather than
re-running the init script over a stale one.

## Restart recovery

No new script — this rehearses the same live paper session
`scripts/rehearse_kill_switch.py` or `deploy/trade.sh` starts, so it is a
manual procedure on top of the existing runner rather than a separate tool.

1. Start a paper session: `./deploy/trade.sh start <deployment_id>
   <account_id> <currency> <strategy> live [poll_seconds]` (or the
   kill-switch script above, adapted for `database_enabled=True`) against a
   broker sandbox, with the reference TimescaleDB running so state is
   durable.
2. Let it place at least one order and reach a steady polling state.
3. Kill the process hard, mid-cycle: `docker kill <container>` (or
   `kill -9 <pid>` for a non-Docker run) — not `docker stop`, which allows a
   graceful shutdown the recovery test needs to rule out.
4. Restart the same command.
5. Confirm in the logs: `Restored runtime state: key=... run_id=... cycle=...
   orders=N ...`, and specifically that `run_id` matches the killed run and
   `orders` reflects what was actually resting at the broker.
6. Confirm no duplicate order was placed for the cycle that was interrupted
   — cross-check the broker's order history against `active_orders` in the
   restored state and against `position_events` in TimescaleDB — and that
   each entry the start dropped unsent is named in a **Decision Skipped**
   alert.
7. Confirm the state-store lease behaves correctly: attempt to start a
   second instance against the same `config_hash` while the first is
   running: `_state_store.acquire_lease` must refuse it (single-process
   lease guard).
