# Margin is an account-level requirement set by the instrument

Date: 2026-12-05
Status: Accepted

## Context

Margin is modelled today as a per-position cash lock. Opening a position
debits `notional * margin_rate` from cash, closing it credits the same amount
back, and the only margin check anywhere is whether that debit fits in cash.
The rate lives on the market (`MarketConfig` in
`librae/config/market_config.py`), per side, and any run may replace it through
`cost_overrides` / `symbol_cost_overrides`. `margin_mode` labels who set the
rate but changes nothing.

That shape produces seven defects, each reproduced with a synthetic run:

1. **No account-level check.** Admission compares the order's outlay with
   cash, and cash ignores unrealized loss. A TX-like contract (multiplier 200,
   initial rate 0.075) with 1,500,000 balance opens 3 at 20,000, then adds 2 at
   19,000 while equity is 900,000, below the 1,425,000 initial margin five
   contracts need. At 16,000 the run reports equity of -2,100,000 and keeps
   going. `maintenance_margin_rate` defaults to 0, so nothing ever stops it.
2. **Setting a maintenance rate makes it worse, not better.** Liquidation is
   per position (`CostModel.liquidation_price`, an isolated-margin formula), so
   with maintenance 0.05 the same position is liquidated at a 2.5% adverse
   move whatever cash the account holds. Its settlement
   (`close_position` in `librae/core/executor.py`) credits
   `margin_locked + gross_pnl - costs`, which returns the remaining maintenance
   margin to the trader, and a gap through the level fills at the open, so the
   loss can exceed the isolated margin it was supposed to be capped at.
3. **Margin is a market and strategy parameter.** One rate per market and side
   cannot describe instruments whose exchange sets margin per contract, and a
   strategy config can set any rate it likes for any symbol.
4. **Spot can be levered for free.** A spot symbol overridden to
   `long_margin_rate: 0.2` holds five times its cash with no margin-loan
   interest charged.
5. **TAIFEX margin is a ratio from one date.** `tw_futures` uses 0.075, derived
   from one revision of TAIFEX's published amounts. TAIFEX publishes absolute
   per-contract amounts (initial and maintenance) and revises them over time,
   so on older history the ratio misstates margin.
6. **A levered perpetual can never be liquidated.** A perp leg configured at
   5x with maintenance 0 has no liquidation level at all, while the legs of a
   hedge silently share one cash pool.
7. **A bankrupt account cannot be reported.** Nothing stops equity going
   negative, and `compute_all` (`librae/core/metrics.py`) refuses any
   equity point at or below zero, so the run in defect 1 fails in
   `Backtest.build_output` with `equity_values must be finite and positive`,
   and `refresh_performance` would fail the same way.

Verified correct and kept: per-position cash and PnL accounting across
modes x long/short x open/add/reduce/close (equity is right; only the margin
model around it is wrong), and backtest and sim share one executor path.

The root cause is one modelling choice: margin is treated as **cash that
leaves the account per position**, instead of as **a requirement the account's
equity must cover**, set by the instrument and checked across the whole
account. Defects 1 to 6 follow from it, and defect 7 is what the missing
check lets happen, so the fix replaces the model rather than patching each
case.

## Mainstream practice

Bracketed numbers refer to [Sources](#sources); each was read in the original
(pages fetched 2026-12; engine source at the default branch). Statements
marked *unverified* were not.

**Venues and regulators**

- **TAIFEX** publishes customer margin as an absolute NTD amount per contract,
  in three columns (clearing, maintenance, initial). The 2026/08/12 page
  shows TX 538,000 / 701,000, MTX 134,500 / 175,250, TMF 26,900 / 35,050
  (maintenance / initial) [1]. Initial and maintenance are fixed multiples of
  the clearing margin, which TAIFEX reviews daily [2]. Revisions are
  irregular, announced by press release and effective after the regular
  session closes; three revisions fell between February and April of one
  year [3]. The current-margin page is a snapshot with no history [1, 4].
- **TAIFEX margin call**: when a customer's equity falls below maintenance,
  the FCM calls for it to be restored to the initial level [2], by noon of
  the next business day at the latest; if it is not, the FCM offsets
  positions in the agreed order until equity is at least the initial margin
  (a partial reduction). Separately, if the intraday risk indicator falls
  below the agreed ratio (never below 25%), the FCM offsets all positions [5,
  6, 7].
- **Binance USDⓈ-M**: in cross margin the whole margin balance (wallet
  balance plus unrealized PnL) is shared by all positions; liquidation starts
  when maintenance margin exceeds margin balance, judged at the mark price
  [8]. Maintenance margin is `notional x rate - maintenance amount`, by
  notional bracket, independent of the chosen leverage; initial margin
  follows the leverage [9]. Brackets are published by API [10]. Liquidation
  cancels open orders, reduces with IOC orders until margin is sufficient,
  charges a clearance fee, and hands a bankrupt position to the insurance
  fund [11]. Isolated margin limits the loss to the margin assigned to the
  position [12] (an Academy article, not a rule text).
- **Binance spot margin** charges hourly interest on borrowings [13].
- **Reg T / FINRA**: initial margin is 50% of market value for a long
  equity position and 150% for a short (proceeds plus 50%) [14]; maintenance
  is 25% long, and for a short at $5 or more the greater of $5 per share and
  30% of market value [15].
- **Interactive Brokers** defines Available Funds as equity with loan value
  minus initial margin and Excess Liquidity as the same minus maintenance
  margin [16]; its margin monitor warns that positions "will shortly start to
  be liquidated" when the cushion is gone [17]. That IB liquidates
  automatically rather than issuing calls, and rejects orders without enough
  margin, is *unverified* (the pages returned 403).

**Engines**

- **LEAN**: margin is a model attached to each security. Futures margin is a
  per-contract time series read from `margins/<SYMBOL>.csv`
  (`date,initial,maintenance`) [18]. An order whose initial margin exceeds
  the remaining margin is invalid (`InsufficientBuyingPower`), never shrunk;
  an order that only reduces or closes always passes [19]. The default
  margin-call model checks the portfolio periodically and issues market
  orders sized to cover the shortfall, worst unrealized PnL first [20].
- **NautilusTrader**: `margin_init` / `margin_maint` are rates on the
  instrument, with leverage set per instrument or per account. The risk
  engine denies an order whose initial margin exceeds the free balance.
  Backtest liquidation is opt-in and closes every position once equity over
  maintenance reaches a trigger ratio [21].
- **backtrader**: margin is one per-contract amount on the commission info,
  with no maintenance level; an order that would leave cash negative gets
  status `Margin`; there is no liquidation logic [22].

What this design takes from them:

- Margin terms belong to the instrument; a per-contract time series is the
  established shape for exchange futures (LEAN), a rate of notional for
  perpetuals (Binance, NautilusTrader).
- The check is account-wide: available = equity - initial; trouble starts at
  equity < maintenance (TAIFEX, Binance cross, IB).
- An order that cannot be margined is rejected, not resized; reductions
  always pass (LEAN, NautilusTrader, backtrader).
- A call is met by market reductions sized to the shortfall, restoring
  equity to initial margin (TAIFEX's rule, LEAN's sizing).

## Decision

### 1. One margin model: cross margin per run

A run is one account (see
[One run owns one execution venue](2026-09-09-one-run-owns-one-execution-venue.md)),
and its positions share one margin pool. For each position, at a mark price
and time `t`:

| Position | Initial requirement | Maintenance requirement |
|---|---|---|
| Spot long (fully paid) | market value | market value |
| Spot short | short-sale initial rate x market value | short-sale maintenance rate x market value |
| Contract, rate basis | initial rate x mark notional | maintenance rate x mark notional |
| Contract, per-contract basis | initial amount(t) x quantity | maintenance amount(t) x quantity |

Account state, computed by one core function that backtest, sim and live
planning share:

- `equity` = cash + spot market value (signed) + contract unrealized PnL
- `initial_margin` = sum of initial requirements
- `maintenance_margin` = sum of maintenance requirements
- `available_margin` = `equity - initial_margin` (*amended 2026-12-06*: less
  maintenance margin when that is larger, see
  [Amendment: notional brackets](#amendment-2026-12-06-notional-brackets))
- margin call when `equity < maintenance_margin`

Because a fully paid spot long adds its value to both equity and the
requirement, `equity < maintenance_margin` with no margin position left
reduces to `cash < 0`: contract losses have consumed more than the free
cash and borrowed against the spot holding. The call then sells spot (section
5), so the state always has an exit; spot is never pledged silently.

**Isolated margin is removed**, not repaired. It exists in this engine only
as a per-position liquidation formula; no strategy needs a per-position loss
cap that a `stop_price` does not already express; TAIFEX measures risk over
the whole account [6] and IB over the whole account [16]; and keeping it
would mean per-position margin allocation state that nothing uses. Removing
it removes defect 2 with it: `CostModel.liquidation_price`, the liquidation
level in `resolve_stop_exit`, and the maintenance refund in settlement all
go. An isolated pool, if ever needed, is a separate account and run.

### 2. The instrument owns the margin spec

A margin spec is the single source of a position's requirement:

```python
@dataclass(frozen=True)
class MarginTerms:
    effective_at: datetime        # first instant (UTC) these terms apply
    initial: float                # rate of mark notional, or currency per contract
    maintenance: float
    brackets: tuple[MarginBracket, ...] = ()   # rate basis: the venue's notional brackets

@dataclass(frozen=True)
class MarginSpec:
    basis: Literal["rate", "per_contract"]
    terms: tuple[MarginTerms, ...]       # ascending effective_at; one entry when constant
```

For a rate-basis contract `initial` is `1 / max leverage` and `maintenance`
the maintenance rate. *Amended 2026-12-06*: the spec first held one bracket,
with a `max_notional` cap; rate-basis terms now carry the venue's whole
bracket table instead, see
[Amendment: notional brackets](#amendment-2026-12-06-notional-brackets).

Where it lives and how it is declared:

- **Built-in contracts**: on `ProductInfo` (TX, MTX, TMF; every contract of a
  product shares it) or on a registered `SymbolInfo` without a product.
- **Every other contract** (a perpetual, an unregistered future, a future
  found through a broker's symbol discovery, a direct `Backtest` symbol):
  declared in `instrument_overrides[symbol]["margin"]` as JSON, exactly as
  its multiplier is declared today, for example
  `{"basis": "rate", "initial": 0.008, "maintenance": 0.004}`, the venue's
  brackets as `{"basis": "rate", "brackets": [...]}` (see the amendment), or
  `{"basis": "per_contract", "initial": ..., "maintenance": ...}`.
  `RunConfig` already freezes JSON values only, and direct `Backtest`
  already takes `instrument_overrides`, so no new parameter is needed. A
  declared spec is constant (one entry from the start of time); a schedule
  is a registry feature. A `contract_*` symbol with no spec is refused when
  the instrument is resolved.
- **Spot long**: no spec. Fully paid is the invariant, as `multiplier=1.0`
  is.
- **Spot short**: the market's short-sale terms, a regulation and so
  market-wide (`MarketConfig.short_sale_margin`): `us_equity` carries Reg T
  initial and FINRA maintenance; crypto spot cannot short. A symbol with no
  market (direct `Backtest`) declares `margin` in its override to short.
  `SymbolInfo.can_short` becomes false for any spot symbol without
  short-sale terms (today it is false only for crypto spot), so decision
  preflight refuses the short before it reaches admission.
- Contracts are side-symmetric at TAIFEX and Binance, so there are no
  long/short fields.

Lookup at `t` takes the last terms with `effective_at <= t`. A bar before
the first entry raises: a run outside the spec's coverage is refused rather
than priced with terms from another period.

Overrides: a run may not loosen margin. The one account-level choice venues
expose is perpetual leverage, `instrument_overrides[symbol]["leverage"]`,
which may only tighten: initial rate = `max(spec initial, 1 / leverage)`.
Under cross margin leverage limits only how much can be opened; maintenance
comes from the spec, so no leverage setting can make a position
unliquidatable (defect 6). Live preflight checks the venue agrees: cross
margin mode and the configured leverage on each perpetual, and (*amended
2026-12-06*) declared brackets no looser than the venue's, see
[Amendment: notional brackets](#amendment-2026-12-06-notional-brackets).

### 3. Built-in specs

| Instrument | Basis | Terms |
|---|---|---|
| TX / MTX / TMF | per_contract | TAIFEX customer initial and maintenance amounts, one entry per revision |
| `BTCUSDT_QUARTERLY` | rate | Binance's first-bracket terms for that contract |
| `us_equity` spot short | rate | Reg T 50% initial; FINRA 30% maintenance |
| Crypto spot, US equity long | fully paid | none |

There are no built-in perpetuals; each perpetual declares its own spec,
since brackets, maximum leverage and maintenance rates differ per symbol.

- **TAIFEX**: terms are the customer initial and maintenance amounts of
  each revision, `effective_at` the end of the regular session on the
  effective date the notice gives. TAIFEX offers no history download, so the
  table is compiled from its notices, one entry per notice, and lands in the
  same PR that enforces it. Day-trade margin reductions and concentration
  add-ons are not modelled.
- **Bracket cap**: an entry that would take a rate-basis position past
  `max_notional` is refused (`margin_bracket_exceeded`). A position that
  grows past it through price alone keeps the first-bracket rates, which
  understates maintenance at that size; single-asset research sizes stay
  inside the first bracket, and the full bracket table is the extension if
  one does not. *Amended 2026-12-06*: they do not; the bracket table replaced
  this cap, see
  [Amendment: notional brackets](#amendment-2026-12-06-notional-brackets).
- **Reg T short initial** is 50% because section 7 credits the short's
  proceeds to cash; with them, the account holds the 150% of [14].
- **FINRA short maintenance** is modelled as 30% of market value; the $5 per
  share floor binds only below about $16.67 and is not modelled.
- Binance's clearance fee is not modelled.

### 4. Order admission

- An open, an add, or the opening part of a reversal is admitted only if the
  increase in initial requirement plus estimated costs fits in
  `available_margin`, evaluated at the execution marks (the fill price for
  its symbol, the current open for the others). Reductions and closes are
  never blocked.
- `quantity=None` sizes to available margin (today: to cash). An explicit
  quantity that does not fit is rejected outright, not shrunk, as an
  insufficient-cash order is today. The skip reasons `insufficient_cash`
  and `rebalance_constrained_by_cash` become `insufficient_margin` and
  `rebalance_constrained_by_margin`.
- Portfolio-target additions keep their current proportional scaling, now
  against available margin.
- Grouped (all-or-nothing) decisions keep their staged execution: legs run
  serially on a staged copy, an exit leg releases its requirement before a
  later entry leg needs it, and a group that does not fit fails whole.
  Requirements are summed across legs; hedges get no offset.
- Live keeps its pre-submission free-balance check
  (`_drop_unfunded_entry`), but computes what a group needs as the change in
  the account function's `initial_margin` plus costs over the same legs it
  counts today (`_cash_needed_up_front`: the exit legs queued before the
  first entry, plus every entry leg), not from cash outlays and close
  proceeds (`_cash_needed_by`). Proceeds stop measuring released margin once
  section 7 lands, so the proceeds-based check would refuse a group whose exit leg
  frees the margin its entry needs.
- `AccountSnapshot` gains `available_margin`, so a strategy that sizes
  explicit quantities can see what admission will allow; `cash` alone no
  longer says it once contracts stop moving margin through cash.

### 5. Margin call (backtest and sim)

A call puts the account into one explicit state, **in margin call**, that
lasts until the call is resolved. While it holds, the engine runs only
engine-owned exits, the way a drawdown-halted account does; it differs from
that halt only in being temporary. *Amended 2026-12-06:* the account refuses
only entries and adds; the strategy's closes and a whole-book target's
reductions still run, and count toward the queued reductions (see
[Amendment: closes run during a call](#amendment-2026-12-06-closes-run-during-a-call)).

- **Detection**: at each bar's equity point, after fills, protective exits
  and financing, at the close marks the equity curve records, before the
  strategy sees the bar (where the drawdown check runs). Condition:
  `equity < maintenance_margin`.
- **Sizing**: on a projected copy of the account at the detection marks,
  apply reductions one at a time, each at its mark less estimated exit
  costs, until `initial_margin <= equity` (the level a TAIFEX call restores
  to). Margin positions (contracts and spot shorts) go first, worst
  unrealized PnL first, as LEAN does, each by the smallest executable
  quantity that suffices. Only if the projected account still has
  `equity < maintenance_margin` once they are all closed (projected cash
  below zero) are fully paid spot longs sold, again worst unrealized PnL
  first, by the amount that returns projected cash to zero. If projected
  equity is not positive, everything closes and section 6 applies. Groups
  are not kept together: a venue liquidates legs, not hedges.
- **Queue**: each reduction sets `pending_market_exit_reason = "liquidation"`
  and a new `pending_market_exit_quantity` on the position, with the same
  `decided_at` origin the drawdown queue keeps (`drawdown_exit_origins` in
  the backtest, `_market_exit_decided_at` in `LiveTrader`), so no grid fills
  it on an earlier open. A position that already has a queued exit keeps it:
  a full stop is never shrunk, and sizing counts it as closed.
- **Fill**: `check_stop_targets` closes the smaller of the queued quantity,
  the position, and the participation caps at the open, subtracts the fill
  from the queued quantity, and clears both fields when it reaches zero or
  the position closes. A remainder stays queued for the next bar the symbol
  trades. The unreduced rest of the position stays subject to its own stop
  and take-profit on that bar, as any open position is.
- **State**: set when a call is queued; while set, every strategy decision
  and any `PortfolioWeights` residual is discarded with `decision_skipped`
  (reason `margin_call`) and the bar runs `_execute_steps` with
  `halted=True` (queued exits and protective stops only). Cleared at the
  first equity point where no `liquidation` exit is queued and
  `equity >= maintenance_margin`; if the account is still in call there,
  new reductions are sized and queued and the state stays. Because a
  `liquidation` exit only exists while the state is set,
  `execute_pending_decision_and_stops` never meets one, so its ordering, the
  resting-fill ambiguity check and the residual rules are untouched.
  *Amended 2026-12-06:* only entries and adds are discarded, and a
  `PortfolioWeights` target or residual runs its reductions alone; they go
  through `execute_pending_decision_and_stops`, which now meets a queued
  `liquidation` exit and runs each bar in two phases (see the amendment).
- **Persistence**: the backtest keeps the state in its loop. Sim keeps it as
  `margin_call_active` in `LiveRuntimeState`, beside the positions' queued
  quantities, and bumps `_STATE_SCHEMA_VERSION`. It is not `_halted`: it
  writes no halt file, needs no `reset_halt`, and the console does not show
  it as a halt.
- **End of run**: queued `liquidation` exits that never filled (the final
  bar, a symbol with no later bar, an untradable side) are not an error;
  the end-of-run close takes those positions with the rest. The existing
  error for unfilled queued exits stays for drawdown and protective exits.
- **Records**: a `runtime_events` row of a new type `margin_call` each time
  reductions are queued (`detail`: equity, initial and maintenance margin,
  the reductions), and `position_events` reduce/close rows with reason
  `liquidation`. A backtest keeps its runtime events in `BacktestOutput`
  only, as today; the liquidation rows are what its saved record shows.
- **Granularity**: one check per bar at the close. A wick that recovers by
  the close escapes the call (optimistic on coarse bars); a gap fills at the
  next open (captured). TAIFEX's intraday all-out rule (risk indicator below
  25%) is not modelled separately.

### 6. A bankrupt account ends its run

Defect 7 already exists; the call makes it rarer, but a gap can still take
equity to zero or below. TAIFEX reports a customer who does not restore a
call as in default [23]; Binance hands a bankrupt position to its insurance
fund [11]. Either way the account is finished.

- **Engine**: when an equity point is at or below zero, every position's
  exit is queued (reason `liquidation`), the account halts for the rest of
  the run as a drawdown-halted account does, and `margin_call` is recorded
  with `bankrupt: true`. Equity is not floored.
- **Metrics boundary** (`compute_all`): the period-return series and every
  statistic built on it (returns, Sharpe, Sortino and the rest of
  `summarize_performance`) use the equity curve up to and including the last
  positive point before the first point at or below zero; the bankrupt
  period is not turned into a return, so
  `_validated_period_returns` keeps refusing returns at or below -100%.
  `total_return` is `final / initial - 1` and maximum drawdown is
  `min((v - peak) / peak)` over the raw curve with its running peak, so
  both can pass -100%. `StrategyMetrics` gains `bankrupt: bool`.
- **Storage** (PR 1): `strategy_performance` gains `bankrupt BOOLEAN NOT NULL
  DEFAULT false`; `write_strategy_performance`, `load_performance` and
  `row_to_strategy_metrics` carry it, so `load_backtest_output` reads it
  back.
- **Console**: `with_drawdown` and `period_risk` follow the same rule:
  drawdown and its amount from the raw running peak (`v - peak`,
  `(v - peak) / peak`) instead of through `values / (1 + drawdown)`, and
  period risk from the truncated curve, instead of returning NaN.

### 7. Cash is the wallet balance

With admission on available margin, the per-position cash lock has no job
left, and with per-contract terms that change over time it has no single
value either (the amount at entry and the amount today differ). So the
ledger stops moving margin through cash:

- Contracts: cash changes by costs, realized PnL on reduce/close, and
  financing. Opening a contract debits only its costs.
- Spot: buying debits the notional, selling credits it; a short sale credits
  its proceeds and covering debits the buyback.
- Equity is unchanged (the existing equity assertions are the regression
  test). `calc_equity`, which is public, takes the instrument's kind with
  its cost model so it can value spot at market value and contracts at
  unrealized PnL.
- `position_events.cash_flow` changes meaning for contracts and spot shorts;
  no metric reads it (`closed_trades` uses PnL and financing).
- No run crosses the change: the checkpoint document version is bumped
  with no loadable previous version, so a simulation restarts as a new run
  rather than having its cash restated, and the database keeps its schema
  revision. A row's `cash_flow` therefore means what the build that wrote
  its run meant.
- Live cash reconciliation is not a reason for this change and is left as
  it is: broker `total` means equity on Shioaji and something else on other
  venues, which is why that check only alerts.

### 8. Live

The broker owns margin calls in live. A broker liquidation shows up as a
position mismatch, and periodic reconciliation halts the run and alerts,
as it does for any mismatch; an operator resolves it. Live does not compute
its own margin call: its ledger books no funding or borrow (the venue's
records are authoritative), so a ledger-based call would drift from the
broker's. Live uses the account function only for admission and the
free-balance check.

### 9. Spot borrowing is refused

A spot long's requirement is its full value, with no setting to lower it, so
margin loans cannot be configured. Supporting them (Reg T 50% longs, crypto
margin accounts) needs an interest charge on the borrowed amount; when a
strategy needs that, it is added as a financing kind next to `borrow` in
`librae/core/financing.py`, not as a rate.

### 10. `margin_mode` is removed

Its three values are facts the engine already has: `unlevered` is a spot
long, `fixed` is a spec with no account leverage, `dynamic` is a contract
with a `leverage` setting. `MarginMode`, the `*_margin_mode` fields, and
the `position_events.margin_mode` column and CHECK go. The console reads none
of them.

### What moves where

| Today | After |
|---|---|
| `MarketConfig.long/short_margin_rate`, `maintenance_margin_rate`, `*_margin_mode` | contracts: `ProductInfo` / `SymbolInfo` / `instrument_overrides[...]["margin"]`; spot short: `MarketConfig.short_sale_margin` |
| `CostModel` margin fields, `margin_rate()`, `liquidation_price()` | removed; `CostModel` is costs and multiplier only |
| margin keys in `cost_overrides` / `symbol_cost_overrides` | refused with an error naming the replacement |
| per-position liquidation in `resolve_stop_exit` | account margin call (section 5) |
| `insufficient_cash`, `rebalance_constrained_by_cash` | `insufficient_margin`, `rebalance_constrained_by_margin` |
| `AccountSnapshot(cash, equity)` | adds `available_margin` |
| `INSTRUMENT_OVERRIDE_FIELDS` | adds `margin`, `leverage` |

### Database and console

The `equity_curve` table and the `on_bar` callback stay as they are: the
account's margin numbers travel in `margin_call` events and per position in
`position_events`, which is all the console needs today. Changes, in the
PRs below:

- `runtime_events`: add `margin_call` to the `event_type` CHECK (PR 1).
- `strategy_performance`: add `bankrupt` (PR 1, section 6).
- `position_events` (PR 3): `margin_locked` becomes `initial_margin` (the
  requirement of the position left after the fill, at the fill's mark and
  terms); `leverage` is that position's notional over it; drop
  `liquidation_price`, `margin_mode` and its CHECK, and `margin_roi` (it
  needs the requirement at entry of each closed lot; `net_return` already
  gives the trade's return).
- Readers in the same PR: `librae/backtest/schema.py`,
  `timescale_writer.py`, `console/queries.py`, `console/views/positions.py`
  (liquidation column and buffer, `cash_flow` help text),
  `console/views/performance.py`, `console/views/events.py` (event type
  help), and `seed_fake_data.sql`.

Each schema change bumps the reference revision; the deployment migrates
existing databases. Rows already written keep their values under the runs
that wrote them, which section 7 keeps on one side of its change. They are
not rewritten: a formula over history written under another model is more
likely to corrupt it than fix it.

### Migration of existing configs and results

- Margin keys in `cost_overrides` / `symbol_cost_overrides` fail at
  `RunConfig` construction with a message naming the replacement. A
  perpetual configured with rate 0.2 becomes `leverage: 5` plus its declared
  `margin` spec.
- Downstream application configs that set these keys change in the same
  release window as the PR that refuses them.
- Cached backtests: the cache key is `config_hash` plus the caller's
  `backtest_revision` (`librae/backtest/cache.py`), and librae does not
  inspect its own version. Every PR here changes results without changing
  `config_hash`, so its release note tells callers to change their revision
  (a caller whose revision already covers the librae version gets this for
  free); stale cached results are otherwise served.

## Phasing

Each PR ships on its own and needs independent review (it changes what the
engine writes).

1. **Account margin on today's parameters.** Account-state function;
   admission and sizing on available margin (live free-balance check
   included); margin call through the drawdown path (queue quantity,
   checkpoint version, the in-margin-call state, end-of-run rule); a bankrupt
   account with the `compute_all`, `strategy_performance.bankrupt` and console
   rule;
   `margin_call` runtime event (schema revision); remove isolated liquidation; maintenance read as a rate of
   mark notional, with an interim `tw_futures` maintenance rate in TAIFEX's
   maintenance-to-initial proportion (538,000 / 701,000 of the initial rate);
   refuse a spot long rate below 1; `AccountSnapshot.available_margin`.
   Fixes defects 1, 2, 4, 6, 7.
2. **Cash is the wallet balance.** Section 7, with `calc_equity`'s new
   signature; equity curves of the existing suite unchanged; `cash_flow`
   assertions updated; checkpoint version bumped with no loadable previous
   version, and no schema revision. Lands after PR 1, which already moved
   every check off cash.
3. **Instrument margin spec, with TAIFEX history.** `MarginSpec` on products
   and symbols and in `instrument_overrides`; the TX/MTX/TMF table compiled
   back to the start of the bars backtests use, each entry citing its
   notice; `BTCUSDT_QUARTERLY` terms; market short-sale terms; perpetual
   `leverage` and the live venue check; removal of margin fields from
   `MarketConfig` / `CostModel` / overrides and of `margin_mode`;
   `position_events` columns (schema revision) and console. Fixes defects 3
   and 5. The history lands with the enforcement, so no TAIFEX backtest
   breaks in between.

## Testing

Each counter-example becomes a test that fails on the code before its PR,
for the behavioural reason, not for a missing name:

| Test | Fails before because |
|---|---|
| TX-like scale-in: the add of 2 at 19,000 with equity below five contracts' initial margin is skipped with `insufficient_margin` | the add fills |
| The same run sliding to 16,000 queues a margin call at the first equity point below maintenance and reduces at the next open, restoring initial margin after exit costs | no call; equity reaches -2,100,000 |
| A gap that takes equity below zero ends in a bankrupt account whose output builds, saves and loads back, with `bankrupt` set and total return and drawdown below -100% | `build_output` raises |
| One position with maintenance set and ample free cash is not liquidated at a 2.5% adverse move | isolated liquidation fires |
| A gap through the call level: equity after the forced fill equals equity before less the loss at the fill price and costs, with no margin refunded | settlement refunds maintenance margin |
| Perp at 5x with a declared spec is reduced once equity falls below maintenance | never liquidated |
| Spot long plus perp short, price up: the perp is reduced first; spot is sold only for the cash deficit left; the next equity point is not in call | legs share all cash; no call |
| A call on the bar that also carries a pending decision, a resting limit, or a `PortfolioWeights` residual: the decision and residual are skipped with `margin_call`, no `AmbiguousBarOrderingError` | no call |
| A reduction capped by participation keeps the account in call, with decisions skipped, until the remainder fills; the state then clears | no call |
| Two spot longs and a perp: the perp's projected loss and exit costs decide whether spot is sold, worst unrealized PnL first | no call |
| A position with a queued full stop is not shrunk by a call | no call |
| A call on the final bar, or a remainder still queued at the end, is recorded and the run completes | no call |
| A call queued on a non-aligned grid fills no earlier than its `decided_at` | no call |
| A sim restored from a checkpoint in margin call keeps the state and fills the queued reduction; no halt file is written | no state |
| Live group `[close A, open B, open C]` needs B's and C's requirement less A's release; `[open A, open B]` counts both entries | (PR 2) proceeds no longer include margin |
| A spot long configured with a rate below 1 is refused | it runs levered, interest-free |
| Per-contract terms switch at their effective instant; a bar before coverage raises; an unregistered contract without `margin` is refused | no schedule |
| Backtest and sim produce the same `margin_call` events and liquidation fills on the same bars | new path |
| Grouped decision whose summed initial requirement exceeds available margin fails whole; one whose exit leg frees the margin succeeds | admission uses cash |

The backtest/sim equivalence test follows the pattern in
`tests/engine/test_time_in_force.py`.

## Alternatives considered (not adopted)

- **Repair isolated margin** (cap the loss at the isolated margin, forfeit
  the rest, keep per-position liquidation). Correct for one Binance setting,
  but leaves defect 1 open: an account-level check is needed anyway, and two
  liquidation models in one account contradict each other.
- **Keep the cash lock and add an account check beside it.** Two margin
  numbers per position (locked at entry, required now) that disagree as soon
  as terms change; the lock would need per-lot state only to release it.
- **Forced reductions ahead of the strategy's decision on the same bar.**
  Needs a new step before `execute_pending_decision_and_stops`, collides
  with resting fills and residuals, and lets a decision made before the
  call add exposure the call is removing. The in-margin-call state has
  none of that.
- **A fixed one-bar halt.** A capped remainder, or a symbol with no bar on
  the next event, would carry a queued exit into a normal bar and hit the
  ordering conflicts above; the state ends when the call is resolved
  instead.
- **Spot never force-sold.** Leaves an account whose cash went negative
  permanently in call with nothing to reduce.
- **Account margin series in `equity_curve`.** Changes the `on_bar`
  integration contract and the table for numbers no reader needs yet;
  `margin_call` events carry them when it matters.
- **Live margin-call alert from the ledger.** The live ledger books no
  funding or borrow, so it would drift from the broker's view and alert
  wrongly; the broker's liquidation already halts the run.
- **Intrabar detection at each position's adverse extreme.** Exact for one
  position, but for a hedge it combines the two legs' worst prices, which
  cannot occur together.
- **Model margin-loan interest now.** No strategy borrows to buy spot.
- **Full maintenance bracket tables for perps.** Single-asset research stays
  in the first bracket. *Amended 2026-12-06: adopted.* Strategies run perps at
  5x or 2x, far past the notional of the first bracket (75x to 150x), so the
  first bracket either refused their positions or, declared at the bracket
  their leverage reaches, overstated maintenance many times over; see
  [Amendment: notional brackets](#amendment-2026-12-06-notional-brackets).

## Consequences

- A backtest can no longer run past a margin call or hold positions its
  equity cannot margin; a bankrupt account produces a report instead of an
  exception. Results for levered strategies get worse where they were wrong.
- Margin settings leave strategy configs; a strategy's only margin choice is
  perpetual leverage, and a perpetual declares its venue's terms once.
- TAIFEX terms become data to keep current: each revision is one table
  entry, and a run outside coverage is refused.
- `position_events` loses three columns, and runs written after section 7
  lands read `cash_flow` as wallet cash for contracts and spot shorts.

## Decisions taken

The maintainer accepted all seven recommendations:

1. **Isolated margin is removed** rather than repaired.
2. **Margin call rule**: detected at each bar's close; the account stays in
   margin call, running only forced and protective exits and skipping
   decisions, until the queued reductions fill and equity is back above
   maintenance; reductions restore initial margin after exit costs.
   Intrabar detection is not adopted. Amended 2026-12-06: only entries and
   adds are skipped; the strategy's closes run.
3. **Bankrupt account**: a non-positive equity point ends trading for the
   run and metrics report the account as bankrupt; equity is not floored at
   zero.
4. **TAIFEX terms live in librae's product registry**, compiled from TAIFEX
   notices and updated by PR, not in a series the data repository collects.
5. **Cash is the wallet balance**; rows already written keep their values
   rather than their `cash_flow` rewritten. Amended 2026-12-06: while only
   simulations run, engine changes may break checkpoint compatibility, so
   simulations restart as new runs across the change and no run spans it;
   this replaces recording a cutover time.
6. **Spot margin loans are refused** until a strategy needs them.
7. **`liquidation_price`, `margin_mode` and `margin_roi` are dropped** from
   `position_events`.

## Amendment 2026-12-06: notional brackets

The first-bracket spec was wrong for how strategies use perpetuals. They run
them at 5x or 2x, where the venue allows far more notional than its first
bracket (75x to 150x) does, at a higher maintenance rate less an amount. With
one bracket a run either refused those positions (`max_notional`) or declared
the bracket its leverage reaches as a flat rate, which overstates maintenance
many times over. With brackets of that shape (0.4% first, 10% at 5x;
illustrative figures, not read from Binance's current table), a 10,000 BTC
position at 5x holds 40 of maintenance under the brackets and 1,000 under the
flat rate, and a fully used 5x long is called after an 11% fall instead of
about 20% (a short after a 9% rise instead of about 19.5%).

Binance's rules, read in [9, 10, 24, 25] and in ccxt's implementation [26]:

- Each symbol has brackets by notional (`notionalFloor`, `notionalCap`), each
  with a "Max initial leverage" (`initialLeverage`), a maintenance rate
  (`maintMarginRatio`) and an amount (`cum`, "Auxiliary number for quick
  calculation"; zero in the first bracket of every example) [10, 26].
- Maintenance margin = position notional x the rate of the bracket the
  notional is in - that bracket's maintenance amount [24]; it "is always
  calculated in the same way, regardless of what leverage you select" [9].
  Binance's examples: 10 BTCUSDT at 26,000 hold 260,000 x 1% - 1,300 = 1,300;
  3,500,032.458 of notional holds 2.5% less 16,300 [24].
- Initial margin "is determined by the leverage you select", and "Higher
  leverage allows for a smaller notional position size, while lower leverage
  allows for a larger one" [9]; setting a leverage returns the
  `maxNotionalValue` it allows [25]. That the cap at a leverage is the cap of
  the last bracket whose maximum leverage reaches it is inferred from these
  fields; Binance states no formula.
- ccxt takes a notional's bracket as the last whose floor it reaches [26].

Decision:

- Rate-basis terms may carry the venue's bracket table
  (`MarginTerms.brackets` of `MarginBracket`: `notional_cap`, `max_leverage`,
  `maintenance`, `maintenance_amount`; a bracket's floor is the previous
  cap), declared as `instrument_overrides[symbol]["margin"] = {"basis":
  "rate", "brackets": [...]}`. It replaces `max_notional`, which is removed
  with every reader. Terms without brackets keep the flat `initial` and
  `maintenance` rates.
- Maintenance per position: its notional x its bracket's rate - its bracket's
  amount. A position grown past the last cap by price stays on the last
  bracket.
- Initial: notional / leverage, with the configured `leverage`, else the first
  bracket's maximum. An entry is refused (`margin_bracket_exceeded`) only
  when the position's notional would pass the cap of the last bracket whose
  `max_leverage` reaches that leverage. A lower leverage raises the initial
  rate and reaches later brackets, as on the venue; it still never loosens
  the rates (section 2).
- The amounts must keep maintenance continuous at every cap (zero at zero
  notional), or the declaration is refused. Binance publishes no formula for
  its amounts nor which bracket a notional exactly at a cap falls in;
  continuity makes that question moot, and the two brackets of its worked
  examples meet continuously at 1,000,000 of notional
  (1,000,000 x 1% - 1,300 = 1,000,000 x 2.5% - 16,300; that 1,000,000 is
  the floor is *unverified*). A typo in an amount is refused instead of
  moving the call level.
- One function serves every stage, as section 2 requires: admission and
  sizing, the margin call, `ctx.account.available_margin`, live planning and
  its free-balance check, and the venue's leverage check.
- `available_margin` is equity less the larger of initial and maintenance
  margin, and a margin call restores it to zero. They differ only when a
  position grown past its cap by price needs more maintenance under its
  bracket than its leverage's initial rate asks. Measured against initial
  margin alone, that account would admit entries while below maintenance, an
  entry could put it in call at unchanged prices, and a call would reduce
  nothing.
- Under brackets the surplus a reduction leaves is concave in its size, not
  monotone: once a position shrinks into brackets whose maintenance rate is
  below the exit cost rate, closing more costs more than it releases. The
  call's sizing climbs to the peak before searching, so it does not close a
  whole position (and then cut the next) where part of it suffices.
- Live preflight reads the venue's brackets (ccxt `fetch_leverage_tiers`,
  which carries Binance's amount only in each tier's raw `info.cum` [27]) and
  compares them with the declared ones over every notional an entry may reach
  at the run's leverage. A declaration less conservative anywhere there
  (lower maintenance at some notional, a higher cap at that leverage, a
  higher `max_leverage`) refuses the start: the engine would admit positions
  the venue refuses, or keep one the venue liquidates. A stricter one starts
  with a warning, since it only admits less or calls sooner than the venue.
  Without a configured `leverage` the venue may hold a higher one than the
  engine's, which reaches fewer brackets, so the cap at the venue's own
  leverage must also reach the engine's.
- Only Binance's linear contracts are compared. ccxt fills the same unified
  fields with a COIN-M bracket's quantity and with OKX's contract sizes [27],
  so other tiers are not notional brackets; such a contract, or a ccxt class
  that reports no tiers, starts with a warning.
- Not compared: maintenance past that cap, which only a position grown there
  by price reaches, and rate-basis contracts declared with flat rates.

## Amendment 2026-12-06: closes run during a call

Section 5 discarded every strategy decision while the account was in call,
closes included, although section 4 says reductions and closes are never
blocked. A research rerun on TAIFEX monthly contracts, each its own symbol,
met the consequence: in call across a roll, the strategy's close of the
expiring month was discarded with its opening leg. Once that month's bars
ended, what was left of the position could not be closed: a reduction still
queued on it never filled, which keeps the account in call, refusing every
entry, for the rest of the run, and the end-of-run close left it open
(`force_close_incomplete`, cause `no_bar`). A continuous series whose bars
name their contract failed outright instead: the discarded exit carried the
position into the next contract's bar, which the roll guard refuses.

Decision:

- **Only entries are refused.** While in call, every `long` or `short`
  intent, new or pending (resting ones included), is skipped with
  `decision_skipped` (reason `margin_call`, with its `action` and any
  `group_id`). Every `close` intent is kept and executes
  (`refuse_entries_in_margin_call` in `librae/core/executor.py`, shared by
  backtest and sim).
- **Closes in a call are best effort.** A kept close loses its `group_id`
  and fills as far as its own bar allows. A roll that closes the old month
  and opens the new one therefore closes the old month alone, and the
  strategy opens the new month with a later decision once the call is
  resolved. A group of closes only, such as a spread's unwind, is split the
  same way. All-or-none would undo the close the call needs whenever one leg
  falls short of its bar's volume, leaving an expiring month open past its
  last bar; and section 5 already liquidates legs, not hedges, because a
  venue does.
- **A whole-book target runs its reductions.** A `PortfolioWeights` target or
  residual is kept; in call it executes only its reductions
  (`execute_portfolio_weights(reductions_only=True)`, or the residual's
  reduction legs), and each addition it would make is skipped as
  `margin_call` with `decision: portfolio_weights`. A queued `liquidation`
  does not take its symbol's rebalance legs over, as a stop or target does:
  the legs' own reductions count toward it.
- **The open runs first, and a close and a queued reduction count toward
  each other.** `execute_pending_decision_and_stops` fills the decision's
  orders marketable at the open, then the queued market exits, which belong
  to the open and read no trigger price. Then limits that reach their price
  only after the open, on what the open left of each position and of its
  liquidity budget; then stops and targets, the open's own crossings
  included, exactly as when nothing fills inside the bar. A strategy close at
  the open fills before the queued reduction, which then takes only what is
  still owed on that symbol (`count_closes_toward_call` in
  `librae/core/margin.py`); a limit close inside the bar follows the
  reduction at the open and takes only what it left owed
  (`_less_liquidated`, skipped as `covered_by_liquidation` when nothing is).
  Either way a position ends where the larger of the two reductions leaves
  it, never below: the strategy's own close meets the call as far as it goes,
  as a customer's does before the deadline after which the FCM offsets what
  is still owed [5, 6, 7]. A remainder too small for an order is rounded up
  as the call's own sizing rounds. Queued exits run at the open because that
  is when they fill, and a limit not marketable there can only fill later, so
  ordering them is not a guess. A stop or target the bar triggers on a symbol
  a limit fills inside the bar still cannot be ordered against that fill and
  raises `AmbiguousBarOrderingError`, as does a whole position the open still
  owes a market exit (its side closed, or its volume spent), which must not
  be traded around; while either can happen, the bar runs on a copy committed
  only once the check passes. A position the open closed lends no same-bar
  protection to one a limit opens inside the bar, which starts on the next
  bar as any resting fill's does.
- **Quantities stay executable.** Every position quantity, queued exit
  quantity and rebalance remaining quantity is written through one function,
  `on_quantity_grid` in `librae/core/utils.py`, and so is every broker fill:
  within a millionth of the instrument's step of a multiple of it, it
  becomes that multiple exactly, zero included, and without a step it
  becomes zero at or below the engine's zero tolerance. A venue enforces its
  step, so a quantity farther from the grid is a data error and raises;
  kept, it would leave every later reduction a fraction short of the grid
  and a remainder no order could close. A target, a volume budget or a
  position limit's headroom need not be on the grid: `near_quantity_grid`
  snaps it the same way and keeps any other value, before it is rounded down
  to an executable quantity. Whether a close leaves anything is decided on
  that same written value, so a close and the reduce after it cannot
  disagree. `PositionState` snaps its two quantities on every write,
  whatever path writes them: a simulated or live fill, a margin call, a
  restored checkpoint. Its step is not part of its state: whoever creates or
  restores a position sets it from the run's instrument, a checkpoint keeps
  the shape it had, and a restored position in a symbol the run does not
  trade is refused, as is one off that step's grid or snapped to zero by it.
  Stored quantities are checked as stored, before they are snapped, and
  refused at or below the zero tolerance. Binary arithmetic had left 0.099
  less 0.085 at 0.013999999999999999, which a full exit rounded down to
  0.013, leaving a remainder below the minimum order that no exit could
  close, so a margin call queued on it never ended. Rounding down to the
  step stays exact and never rounds up, so no order is sized above the
  quantity held or asked for. Every reduction, in backtest, sim and live
  planning alike and the end-of-run close included, goes through the
  instrument's size rules and stops short of a remainder below the minimum,
  leaving the smallest executable quantity instead and reporting the
  difference as `quantity_not_executable`; a whole-book target is planned
  the same way, so a target below the minimum is reached as near as an order
  can, not left as a residual no order fills. A position that is below the
  minimum already is skipped as `quantity_not_executable`, never closed
  where a venue would refuse the order.

Contract expiry itself, a position still held once its contract's bars
end, is not handled by this amendment: neither runtime settles or rolls a
contract, and the strategy exits by the last bar, as the roll above does.

Tests, each failing on the code before for the behavioural reason:

| Test | Fails before because |
|---|---|
| A strategy close on the call's bar of one, two, or all of three contracts, two queued: the position ends at one, one, zero, never below | the close is skipped and the reduction takes two |
| A roll in call on the expiring month's next-to-last bar closes it on its last bar and refuses the new month's leg; an entry is admitted once the call is resolved | the roll is skipped; one contract is left with no bar to close on |
| Backtest and sim run that roll alike | as above |
| A continuous series in call exits on `exit_before_roll` before its contract changes | the exit is skipped and the roll guard raises |
| A limit close reached inside the bar after the reduction at its open closes only what the reduction left | `AmbiguousBarOrderingError` |
| A carried market exit fills at the open before a limit inside the bar | `AmbiguousBarOrderingError` |
| A limit opened inside the bar after the open closed the old position gets no same-bar target | `AmbiguousBarOrderingError` |
| A buy limit inside the bar where selling is closed and a target the open crossed, or a carried stop, cannot fill, raises | (holds before; keeps the open from reading trigger prices) |
| A strategy close that would leave less than the minimum stops at the smallest executable remainder | it leaves dust no order can close |
| A whole-book target below the minimum is planned to the smallest executable remainder, under every residual policy | its residual cannot fill; the fail policy aborts |
| A target of zero sold over two bars, 0.085 then 0.014 of 0.099, closes the whole position | the residual is left at 0.013999999999999999 and never fills |
| Random adds, partial closes and queued exits on steps 1, 0.25, 0.001, 0.003 and 100 keep every quantity on its grid, and a full close reaches zero | (new invariant) |
| A volume-capped end-of-run close leaves a remainder an order could close | it leaves 0.005 below the 0.01 minimum |
| A venue fill of 9.9999995 of 10 on a 1.0 step closes the position; one of 9.5 raises and books nothing | 0.0000005 is left held; 9.5 is booked |
| Quantities 1.0 less 0.99999 on a 0.00001 step and 5000 less 4999.97 on a 0.001 step snap onto the grid | the residue is kept, and a full exit rounds it down a step |
| A checkpoint keeps no step, refuses a stored boolean, non-finite or zero-tolerance quantity before snapping it, and a restored position without an instrument, off its step or snapped to zero is refused | a quantity within the zero tolerance or off the step is restored |
| A position below the minimum is skipped as `quantity_not_executable`, not closed | (holds before; keeps whole exits under the size rules) |
| A grouped close in call meeting a bar with volume for part of it closes that part | the one-leg group rolls back to nothing |
| A whole-book target in call closes its reductions and refuses its additions, under the discard and deferring residual policies | the target is skipped whole |
| A strategy close leaving 0.006 owed, below the 0.01 minimum, closes 0.01 instead | the close is skipped |
| A full reduction after partial closes takes the whole position | it rounds down and leaves dust that keeps the call open |
| A simulation refuses an entry still resting when the call starts | (coverage) removing that refusal fails it |

## Sources

Pages fetched 2026-12; engine source read at each project's default branch.

1. TAIFEX, 期貨保證金一覽表 (index futures margin), https://www.taifex.com.tw/cht/5/indexMarging
2. TAIFEX, 指數選擇權保證金 (margin rules text), https://www.taifex.com.tw/cht/5/margingReqIndexOpt
3. TAIFEX press release on a margin revision, https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/%E6%96%B0%E8%81%9E%E7%A8%BF(58).pdf
4. TAIFEX, margin detail page, https://www.taifex.com.tw/cht/5/indexMargingDetail
5. TAIFEX, 期貨商交易及風險控管機制專案 Q&A, https://www.taifex.com.tw/chinese/event/%E6%9C%9F%E8%B2%A8%E5%95%86%E4%BA%A4%E6%98%93%E5%8F%8A%E9%A2%A8%E9%9A%AA%E6%8E%A7%E7%AE%A1%E6%A9%9F%E5%88%B6%E5%B0%88%E6%A1%88%E6%9C%9F%E8%B2%A8%E4%BA%A4%E6%98%93%E4%BA%BAQ&A.pdf
6. TAIFEX, 高風險帳戶通知及風險專有名詞, https://www.taifex.com.tw/chinese/event/afterhourstrading/4.%E9%AB%98%E9%A2%A8%E9%9A%AA%E5%B8%B3%E6%88%B6%E9%80%9A%E7%9F%A5%E5%8F%8A%E9%A2%A8%E9%9A%AA%E5%B0%88%E6%9C%89%E5%90%8D%E8%A9%9E.pdf
7. E.SUN Securities, futures risk-control notice (an FCM's implementation), https://www.esunsec.com.tw/futures/notice/risk
8. Binance, Three misconceptions about liquidations, https://www.binance.com/en/blog/futures/three-misconceptions-about-liquidations-in-binance-futures-5845477141003990750
9. Binance, Leverage and margin of USDⓈ-M futures, https://www.binance.com/en/support/faq/leverage-and-margin-of-usd%E2%93%A2-m-futures-360033162192
10. Binance API, Notional and leverage brackets, https://developers.binance.com/docs/derivatives/usds-margined-futures/account/rest-api/Notional-and-Leverage-Brackets
11. Binance, Futures liquidation protocols, https://www.binance.com/en-IN/support/faq/binance-futures-liquidation-protocols-360033525271
12. Binance Academy, Isolated margin and cross margin, https://www.binance.com/en/academy/articles/what-are-isolated-margin-and-cross-margin-in-crypto-trading
13. Binance, Daily interest rate for margin trading, https://www.binance.com/en/support/faq/daily-interest-rate-for-binance-margin-trading-360030157812
14. 12 CFR 220.12 (Regulation T supplement: margin requirements), https://www.law.cornell.edu/cfr/text/12/220.12
15. FINRA Rule 4210, https://www.finra.org/rules-guidance/rulebooks/finra-rules/4210
16. IBKR, Margin requirements, https://www.ibkrguides.com/orgportal/homemenu/marginrequirements.htm
17. IBKR, TWS margin monitoring, https://www.ibkrguides.com/traderworkstation/margin-monitoring.htm
18. LEAN, `Common/Securities/Future/FutureMarginModel.cs`, https://github.com/QuantConnect/Lean
19. LEAN, `Common/Securities/BuyingPowerModel.cs`, https://github.com/QuantConnect/Lean
20. LEAN, `Common/Securities/DefaultMarginCallModel.cs`, https://github.com/QuantConnect/Lean
21. NautilusTrader, `crates/backtest/src/config.rs`, `crates/backtest/src/exchange.rs`, the risk engine, and `docs/concepts/accounting.md`, https://github.com/nautechsystems/nautilus_trader
22. backtrader, `backtrader/comminfo.py` and `backtrader/brokers/bbroker.py`, https://github.com/mementum/backtrader
23. TAIFEX, default handling page, https://www.taifex.com.tw/cht/4/defaultPage
24. Binance, How to calculate liquidation price of USDⓈ-M futures contracts, https://www.binance.com/en/support/faq/b3c689c1f50a44cabb3a84e663b81d93
25. Binance API, Change UM initial leverage (portfolio margin; the USDⓈ-M page would not render), https://developers.binance.com/docs/derivatives/portfolio-margin/account/Change-UM-Initial-Leverage
26. ccxt, `python/ccxt/binance.py` (`parse_market_leverage_tiers`, `parse_account_position`, `load_leverage_brackets`), https://github.com/ccxt/ccxt
27. ccxt 4.5.66 as installed (not the default branch): `python/ccxt/binance.py` (`fetch_leverage_tiers`, `parse_market_leverage_tiers`) and `python/ccxt/okx.py` (`parse_market_leverage_tiers`, which reads `minSz`/`maxSz` into `minNotional`/`maxNotional`), https://github.com/ccxt/ccxt

Not obtained (待取得): IBKR's margin, margin-rate and liquidation pages on
interactivebrokers.com (HTTP 403); the full text of TAIFEX business rule
article 57-1; a TAIFEX historical margin table (none found; likely does not
exist); Binance's current clearance-fee rates; Binance's current BTCUSDT
bracket table (the endpoint needs an API key, the web table is drawn by
script); Binance's USDⓈ-M Change Initial Leverage page (served truncated); a
Binance statement of how its maintenance amounts are derived.
