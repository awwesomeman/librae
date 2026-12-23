# Accounts, financing and margin

Account-level strategies, candidate universes, position financing and margin.
Part of the [engine usage guide](../engine-usage.md).

## Contents

- [Account and multi-asset / stock-picking strategies](#account-and-multi-asset--stock-picking-strategies)
- [Static candidate universe and point-in-time selection](#static-candidate-universe-and-point-in-time-selection)
- [Position financing cash flows](#position-financing-cash-flows)
- [Account margin](#account-margin)

## Account and multi-asset / stock-picking strategies

Each run owns exactly one named account, which is the cash and PnL SSOT for
every configured symbol. The account has one currency and one
cash/equity/risk ledger. `RunConfig.account` and `BacktestOutput.account` are
scalar values; `account_id` remains a stable persistence and reporting key.

Strategies normally use `ctx.cash` and `ctx.equity`; `ctx.account` and
`ctx.account_id` expose the same ledger when its currency or explicit id is
useful. `ctx.cash` is the wallet balance, not what an entry may still use:
that is `ctx.account.available_margin` (see [Account margin](#account-margin)). A deployment with separate broker accounts or currencies runs one
Librae engine per account and coordinates them outside the engine. Librae does
not provide FX conversion, transfer, borrowing, settlement, cross-account
netting, or atomic execution across runs.

Process lifecycle, restart policy and resource isolation belong to an external
process manager (Docker, systemd, Kubernetes); the engine holds a durable
account lease before any broker reconciliation or order work, so separate
launch paths cannot concurrently control the same declared `account_id`.
Readiness is published only after restored state, durable ownership, and
startup broker reconciliation have completed.

These identities have deliberately separate meanings:

| Identity | Meaning |
|---|---|
| `config_hash` | Resolved engine configuration; excludes orchestration and source revision |
| `runtime_revision` | Caller-owned code/image identity accepted by one live checkpoint |
| Image digest or image ID | Deployment artifact identity; the reference Docker flow passes the selected image ID as `runtime_revision` |
| `deployment_id` | Stable external process slot across restarts and revisions |
| `run_id` | Engine run identity restored from the accepted checkpoint |

The repository's deployment acceptance path remains outside the engine. It
publishes the real combined-source image through `build_push.sh` to a
disposable OCI registry, pulls it back by digest, and starts broker-free
processes from it with `trade.sh` against the reference Compose database.
This certifies packaging, Compose, schema, service-network, and
process-lifecycle wiring. It
does not certify registry authentication, cloud security policy, broker
credentials, market data, or order execution.

Within an account the engine is portfolio-level. `on_bar()` can return
`OrderIntent`s for multiple symbols. `OrderIntent.quantity=None` spends the
account's available margin (`ctx.account.available_margin`, see
[Account margin](#account-margin)), so multi-symbol decisions should normally
use explicit quantities.

For allocation strategies, return one `PortfolioWeights` instead:

```python
from librae import PortfolioWeights

return PortfolioWeights(
    weights={"AAA": 0.50, "BBB": 0.45},
    reason="monthly allocation",
)
```

The strategy timestamps the target implicitly by returning it for `ctx.ts`
(bar T). The engine resolves it on T+1 using each symbol's actual fill price and
portfolio equity at those same execution prices. The run's `ExecutionPolicy`
selects the simulated fill field; allocation intent does not override execution
semantics.
If an execution bar has a required order side marked untradable,
`max_rebalance_delay_bars` may defer the entire rebalance until every required
side is tradable on one event. No leg fills early. The zero default fails on
the first unavailable execution event; a positive value is a strict upper
bound. Backtests also raise when the sample ends while deferred. Live targets
persist the delay count and wait for a coherent new completed-bar snapshot;
broker-resting time is bounded separately by `live_order_timeout_seconds`.
By default (`"discard"`), a liquidity-constrained fill's unfilled residual is
dropped after its bar.
Set `rebalance_residual_policy="defer_all"` or `"defer_symbols"` to retain
unfilled portfolio quantities across bars. The former waits when any residual
symbol is unavailable; the latter lets independently tradable symbols progress.
Both modes require a positive delay bound and are backtest-only.
Positive weights are long, negative weights are short, and a held symbol
omitted from `weights` targets zero. Reductions and closes execute first in
symbol order, then additions use only the margin actually released. If their
initial margin and costs exceed available margin, all
addition quantities receive one common scale factor so symbol ordering does not
starve later assets.

`PortfolioWeights` uses the run's single account as its capital base. A
cross-account hedge or arbitrage strategy must coordinate explicitly sized
orders across separate runs; hedge ratios remain strategy-owned. Why one run
executes through one venue:
[the one-execution-venue ADR](../../decisions/2026-09-09-one-run-owns-one-execution-venue.md).

A symbol is managed by one attribution model at a time. A net position
carries the `group_id` that opened it through every add, close, trade, and
financing record, so it can only be scaled by an intent of that same
identity — grouped-to-ungrouped and ungrouped-to-grouped included. A
`PortfolioWeights` target is ungrouped by nature: it may reduce or flip a
position a group opened (those carry the group's identity out with them),
but a target that would *add* to one raises `ValueError` at planning time,
before any reduction in the same target executes. Close the group first, or
keep that symbol under grouped intents. The check runs on the intents a
strategy returns, never on a confirmed broker fill — a fill is settled
state and is always booked; see the
[group identity ADR](../../decisions/2026-09-07-group-identity-enforced-at-plan-time.md).

Weights need not sum to one; any remainder stays in cash. When
`Backtest(..., record_position_snapshots=True)` is enabled,
`BacktestOutput.position_snapshots` contains quantity, signed market value, and
signed realized weight (`market_value / equity`) for every open position on
every event. `BacktestOutput.allocation_snapshots` adds target weight, achieved
weight, and drift for every configured symbol. Both are opt-in because
retaining O(events × configured symbols) facts can be expensive for a large
universe.

## Static candidate universe and point-in-time selection

Backtest, sim, and live runs use a predeclared candidate universe. For stock
selection, configure a survivorship-bias-free candidate superset and provide
point-in-time membership or eligibility as input data. The strategy filters
the currently eligible observations before ranking or optimization and returns
a complete `PortfolioWeights`; an omitted holding is therefore targeted to
zero.

`ctx.symbols` is the configured universe. `ctx.available_symbols` and
`ctx.bars` contain only symbols with a real current bar, so a temporary missing
observation does not become a universe change. A last-known close is a
valuation mark only and cannot trigger execution, stops, signals, or
holding-age increments.

Runtime discovery of an undeclared instrument is not supported: Librae does
not add or remove symbols, create or cancel market-data subscriptions, or
warm up a newly discovered symbol while a process is running. Those lifecycle
operations require reconfiguration and restart; they are not behavior that
strategy code should emulate.

Per-symbol `OrderIntent`s become eligible on that symbol's next observed bar
(in a backtest or sim, the first that starts once the decision's bars were all
available) and can wait indefinitely without blocking anything else. `PortfolioWeights`
is intentionally synchronous and must be immediately executable when
returned: the strategy checks `ctx.available_symbols` for every non-zero
target and currently held symbol *before* returning one — the engine does not
wait across periods for a grouped decision's data to arrive, and rejects one
that is missing a required bar rather than queueing it. Use per-symbol order
intents for asynchronous cross-market execution.

## Position financing cash flows

Backtest bars may contain a `funding_rate` observation, expressed as a decimal
rate for that payment. `funding_mark_price` is optional; the same event's raw
`close` is used when it is absent. One that is not positive and finite is an
error: sim refuses the perpetual's bar before it fills anything, held or not.
Missing rates mean no payment: the engine never forward-fills them.

`attach_funding_rate(bars, settlements, timeframe=...)` builds the columns, and
the live market-data binding uses it too, so both modes charge a settlement on
the same bar: the bar whose `[ts, ts + timeframe)` contains it, summed when a
bar holds several, or the next bar when it falls in a gap. It also writes
`funding_settled_at`, the bar's latest settlement.

Shadow simulation pays each settlement once, from a perpetual source's
`fetch_funding_rate_history`. It fetches from the last settlement paid, not
from the bars it just fetched, so a settlement published bars late, or one in
bars a restart replays from a `warmup_fetcher`, is still paid. The settlements
are not checkpointed, only that time and what the bars since it are charged on,
so a restart fetches the settlements again and pays none twice. The
`funding_rate` on sim bars is the per-bar sum, for the strategy to read, and
grows when a later fetch brings a settlement the bar holds. Fetched sim bars
carrying `funding_rate` whose source has no `fetch_funding_rate_history` are
refused before they reach the run, rather than left unpaid.

A backtest refuses:

- a `funding_rate` without `funding_settled_at`, or one settlement on more
  than one bar (what an as-of join or forward fill produces);
- `funding_rate` on a symbol whose `instrument_type` is not
  `contract_perpetual`;
- a perpetual with no `funding_rate` at all. Running one without funding
  cost means attaching settlements whose rate is `0`.

Funding is applied after the event's confirmed simulated fills and stops, and
before its equity snapshot and strategy decision. Every fill of the bar comes
first, a stop, take-profit or limit reached inside it included, so the position
left after them pays a settlement in that bar wherever inside it the
settlement fell; backtest and sim order it the same way. Positive rates mean
longs pay shorts:

`cash_flow = -side_sign * quantity * mark_price * multiplier * funding_rate`

where `side_sign` is `+1` for long and `-1` for short. Only the confirmed open
quantity at that timestamp participates. Payments update account cash, equity,
returns, and drawdown without changing execution prices.
`FinancingCashFlowRecord` and `financing_cash_flows` retain the kind, rate,
mark, quantity, multiplier, side, and realized cash flow for audit. Each
payment carries the accruing position's `group_id`/`entry_at`, so it is folded
into that round-trip's PnL and return before trade-level metrics run — a
strategy whose edge is carry rather than price convergence is not scored as if
it had no edge.

A settlement sim reads only after processing its bar, because it was published
late or a fetch failed, is paid on the next bar that has it. It is still charged
on the position and price its own bar left, whatever the account holds by then:
a venue charges the position open at the funding time at that time's mark price
([Binance](https://www.binance.com/en/support/faq/detail/360033525031)).

- The payment's `ts` is the bar it charges, as in a backtest, so its trade
  carries it even when already closed. Each further payment to the same bar is a
  microsecond later, since the `ts` tells a symbol's payments apart.
- Cash and the equity curve take it when it is paid; earlier points are not
  rewritten.
- Sim keeps what each bar left since the last settlement paid, up to
  `MAX_FUNDING_BARS` (`librae/live/state.py`). When no settlement is read for
  longer than that, those in the bars dropped are never charged, and one
  Funding Not Charged [notice](../operational-runbook.md#alert-delivery) per
  outage says so.

### Short borrow interest

Bars may also carry a `borrow_rate`, the decimal rate for *that* accrual event
— like `funding_rate` it is applied as given and never annualized by the
engine. Only shorts accrue it:

`cash_flow = -quantity * mark_price * multiplier * borrow_rate`

Borrowing an asset in order to sell it costs interest and the long side
receives nothing in return, so unlike funding the sign never flips with the
position side. A missing rate means "unknown", not "free": it is skipped, never
forward-filled or defaulted to zero.

A perpetual's holding cost is already expressed by funding, so a perpetual bar
must not carry `borrow_rate` or the position is charged twice. Deciding which
instruments borrow belongs to whoever binds the market data, exactly as
`funding_rate` is bound only for perpetuals.

Paper and live broker modes do not apply these research observations. Broker
balances and exchange funding records remain authoritative. This contract
does not add rate fetching, FX conversion, settlement, transfer, or cross-run
netting.

## Account margin

A run is one account whose positions share one margin pool (cross margin);
[the account-level margin ADR](../../decisions/2026-12-05-account-level-margin.md) records why.
At a set of marks and a time, `librae.core.margin` values:

- **initial margin**: a spot long is fully paid and requires its market
  value; every other position its instrument's initial terms in force at that
  time, a rate of its mark notional or an amount per contract;
- **maintenance margin**: the market value for a spot long, the maintenance
  terms for every other position;
- **available margin**: equity less initial margin, which
  `ctx.account.available_margin` shows the strategy; less maintenance margin
  instead when that is larger, which only a position grown past its bracket
  cap by price can make it.

The instrument owns its terms, a `MarginSpec` (`basis` `rate` or
`per_contract`, and `initial` and `maintenance` by the time they take effect;
rate-basis terms may carry the venue's notional brackets):

| Instrument | Terms |
|---|---|
| TX, MTX, TMF and symbols naming them | TAIFEX's per-contract schedule, one row per revision ([`taifex_margin.py`](../../../librae/config/taifex_margin.py)) |
| any other contract (a perpetual, an unregistered or discovered future, `BTCUSDT_QUARTERLY`) | declared in `instrument_overrides[symbol]["margin"]` |
| spot short | the market's short-sale terms (`us_equity`: Reg T 50% initial, FINRA 30% maintenance); a symbol with no market declares `margin` |
| spot long | none: fully paid |

A declaration holds for the whole run. Flat rates
(`{"basis": "rate", "initial": ..., "maintenance": ...}`) apply at any
notional; a venue that margins by notional bracket, as Binance USDⓈ-M does,
is declared with its bracket table:

```python
instrument_overrides={
    "BTCUSDTPERP": {
        "instrument_type": "contract_perpetual",
        "currency": "USDT",
        "margin": {
            "basis": "rate",
            "brackets": [  # by ascending cap; each floor is the previous cap
                {"notional_cap": 50_000, "max_leverage": 125, "maintenance": 0.004,
                 "maintenance_amount": 0},
                {"notional_cap": 250_000, "max_leverage": 100, "maintenance": 0.005,
                 "maintenance_amount": 50},
                # ... the venue's remaining brackets
            ],
        },
        "leverage": 5,  # optional: the initial rate becomes 1 / 5
    },
}
```

The figures are illustrative: declare the venue's terms (the
[ADR amendment](../../decisions/2026-12-05-account-level-margin.md#amendment-2026-12-06-notional-brackets)
maps Binance's bracket fields). A contract with no terms is refused when its
instrument is resolved, a run may not replace a registered spec, and margin
keys in `cost_overrides` or `symbol_cost_overrides` are refused.

- **Brackets**: a position's maintenance is its notional times its bracket's
  rate less that bracket's amount; a position grown past the last cap by
  price stays on the last bracket. The amounts must keep maintenance
  continuous at every cap (zero at zero), or the declaration is refused.
  Live preflight refuses a table looser than the venue's up to the cap the
  leverage allows and warns about a stricter one
  ([which venues](../../architecture/brokers.md#broker-adapter-design-libraebrokers)).
- **Leverage** (at least 1, rate basis only): the initial rate becomes one
  over it, never below the spec's (with brackets, one over the first
  bracket's maximum when unset); maintenance stays the spec's. A leverage
  above what the spec allows (one over its initial rate) would loosen it and
  is refused. Live preflight checks the venue holds the contract in cross
  margin at that leverage.
- **Notional cap**: with brackets, a position may be opened only up to the
  cap of the last bracket whose `max_leverage` reaches the leverage, so a
  lower leverage reaches later brackets. An entry past it is skipped as
  `margin_bracket_exceeded`, never shrunk, an unsized `quantity=None` entry
  included (give an explicit quantity or a lower `leverage`); a deferring
  rebalance cancels such an addition, and a fully paid spot long is never
  held to a cap.

Spot without short-sale terms cannot be sold short.

Terms are looked up by stage, the same whether or not the run's bars share
one grid: a simulated fill, and the entry admitted with it, under the terms
in force when its bar starts; everything judged at a decision (the equity
point's margin call, `ctx.account.available_margin`, live order planning and
the free-balance check before an order goes out) each symbol under the terms
in force when its own latest bar started. A run with a bar before a spec's
first terms is refused rather than priced with another period's.

Margin is a requirement on equity and never moves through cash, which is the
wallet balance: a contract's entry pays only its costs and its exits realize
PnL, while spot exchanges its notional, a short sale crediting its proceeds
([ledger contract](../../architecture/engine-design.md#design-decisions)).

An open, an add, or the opening part of a reversal is admitted only when its
initial margin plus estimated costs fits in available margin, with the
entry's symbol at its fill price and the other positions at the bar's open;
an explicit quantity that does not fit is skipped as `insufficient_margin`,
never shrunk. Closes are never blocked. A grouped decision runs its legs in
order, so an exit leg releases its margin before a later entry needs it, and
fails whole when its entries do not fit.

In backtest and sim, every equity point (after fills, stops and financing, at
the closes the curve records, before the strategy sees the bar) checks the
account:

- **Margin call**: equity below maintenance margin queues `liquidation`
  market exits that bring available margin back to zero after estimated exit
  costs, on a projected account where exits already queued count as closed.
  Positions held on margin go first, worst unrealized PnL first, each by the
  smallest executable quantity that suffices, or the whole position when
  the rest would be too small to close; spot longs are sold, again
  worst first, only for the cash still short once those are all closed. The
  exits fill at each symbol's next open no earlier than the decision, within
  the bar's liquidity budget; the rest of a position keeps its own stop and
  take-profit. Until they fill and equity covers maintenance again, the
  account opens and adds nothing: entries, whether new, pending or resting,
  are skipped as `margin_call`, and a `PortfolioWeights` target or residual
  executes only its reductions, its additions skipped the same way. The
  strategy's closes still fill, each as far as its bar allows, a group's
  without its entries (a roll closes the month it leaves and opens nothing).
  A close and a queued reduction of the same symbol count toward each other:
  a close at the open fills first and the reduction takes only what is still
  owed, and a limit close inside the bar takes only what the reduction at
  the open left owed (`covered_by_liquidation` when nothing is). Each
  queueing is a `margin_call` runtime event. The state is not a halt; sim
  checkpoints it.
- **Bankrupt**: an equity point at or below zero closes every position at the
  next open and halts the account for the rest of the run. Its metrics set
  `bankrupt`: `total_return` and `max_drawdown` come from the raw curve and
  can pass -100%, while the period statistics stop at the last positive
  point.

The check runs once per bar at the close, so a wick that recovers by the close
escapes the call, and a gap fills at the next open. A reduction still queued
when a backtest ends is taken by the end-of-run close.

Live does not compute margin calls: the broker owns them, and a broker
liquidation surfaces as a position mismatch that halts the run.
