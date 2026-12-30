# Engine design (`librae/`)

Part of the [architecture](../../architecture.md).

## Layout

The package directories under `librae/` are the layers; each module's
docstring states what it owns, and the file list is the source, not this
document.

| Package | Role |
|---|---|
| `core/` | Shared domain model: strategy types, simulated execution, costs, margin, financing, metrics, run configuration. Pure computation, no I/O |
| `backtest/` | Backtest runtime: the bar-by-bar engine and its output schema |
| `live/` | Sim and live runtime: the polling engine, order and checkpoint types, data readiness, halt handling |
| `brokers/` | Broker adapters and their capability declarations ([Broker Adapter Design](brokers.md#broker-adapter-design-libraebrokers)) |
| `db/` | Optional TimescaleDB schema, reader, writer and state store |
| `orchestration/` | CLI and live wiring that connects a `RunConfig` to the engine and optional sinks |
| `notifications/` | Optional alert delivery |
| `console/` | Read-only Streamlit monitoring console (`console` extra) |
| `config/` | Market, symbol and product registries, and the TAIFEX margin schedule |

`integrations.py` holds the stable public protocols and broker value types;
`testing.py` holds the offline feature-causality check. The dependency
direction between layers follows
[Product position and system boundaries](../../architecture.md#product-position-and-system-boundaries).

`librae/core/trading_calendar.py` owns session labels and session-aligned
resampling; `librae/core/liquidity.py` owns lagged completed-session ADV.
Sessions come from `exchange_calendars`; the hours of XTAI and the TAIFEX
calendars come from `_SESSION_HOURS` in that module, rows of segment hours by
the date they took effect, each citing the exchange's record of the change. A
segment keeps the hours in force on the day it opens, so a TAIFEX session has
a night segment only once the venue ran one; a night the venue cancelled while
its session traded is a row in `_CANCELLED_NIGHTS`. Where TWSE or TAIFEX departs
from those sessions, a row in `_XTAI_OVERRIDES` in that module closes a day or
opens one (a weekend day included) for XTAI and the TAIFEX calendars, which
trade its sessions. A row
cites the exchange's announcement or the daily record that shows the day.
Report it upstream, and delete it once a release includes it; a test fails
until then.
Neither belongs in a broker adapter or strategy. `librae/config/symbols.py`
owns each instrument's `calendar_id`. Package dependencies follow
[Product position and system boundaries](../../architecture.md#product-position-and-system-boundaries).

`SIFMA_US`, the US bond market's trading days, has no exchange_calendars
counterpart: `_SIFMA_US_RULES` holds the holidays SIFMA recommends a full
close on, and a row in `_SIFMA_US_OVERRIDES` closes or opens a day against
them, citing the recommendation.

## Execution flow (strategy → engine → output)

This is a different thing from [Optional reference database flows](database.md#optional-reference-database-flows): that one is about the read/write pipeline between DB tables; this one is the call sequence within a single run, from strategy code to the final result.

```
Strategy ETL (utils.py)  →  DataFrame (MultiIndex + signal columns)
                              ↓
Strategy logic (strategy.py)  →  on_bar(ctx) → list[OrderIntent] (optionally group_id-tagged) | PortfolioWeights
                              ↓
Engine (engine.py)     →  execute_order_intents / execute_portfolio_weights
                              ↓
Output (build_output)  →  BacktestOutput (metrics + equity/position/allocation facts + events)
```

The lifecycle terminology and breaking migration are recorded in
[`2026-07-28-strategy-decision-execution-naming.md`](../decisions/2026-07-28-strategy-decision-execution-naming.md).
Run configuration, metadata, and shared-type SSOT decisions are recorded in
[`2026-07-28-run-contract-ssot.md`](../decisions/2026-07-28-run-contract-ssot.md).

## Usage

Concrete usage examples and runtime behavior (backtest/live call patterns,
execution policy, risk controls, funding, reconciliation, staleness
detection, monitoring) moved to
[`docs/guides/engine-usage.md`](../guides/engine-usage.md) to keep this
document scoped to layering, boundaries, and naming conventions.

## Core types

### Strategy layer

| Type | Description |
|------|------|
| `Strategy` | abstract base class, implements `on_bar(ctx) -> list[OrderIntent] \| PortfolioWeights` |
| `Context` | immutable event snapshot: current bars, positions, one account snapshot, callback period index, and the continuous series to exit before their next contract switch (never one the engine rolls) |
| `StrategyDecision` | return type: `list[OrderIntent] \| PortfolioWeights`; `[]` means no decision; one intent per symbol, except a `[close, opposite-side entry]` reversal ([engine guide](../guides/engine-usage/order-contracts.md#reversing-a-position)) |
| `PositionSide` / `OrderAction` / `PositionEventType` | canonical literals reused by strategy, execution, live, and persistence schemas |
| `OrderIntent` | symbol-level instruction: `action` = long / short / close; `group_id` identifies related legs — backtest/sim stage them as one local fill-or-kill unit, while live preflights them before serial broker submission and does not claim venue atomicity (see the [related multi-leg contract](../guides/engine-usage/order-contracts.md#related-multi-leg-order-contract)); `time_in_force` (`day`/`gtc`/`ioc`/`fok`) sets the order lifetime — backtest/sim model it from bar data (eligible-event count plus whether a short fill counts, measured against the engine's own participation limits, never book depth), while live delegates the real lifetime to the broker |
| `PortfolioWeights` | timestamped portfolio weights: next-bar resolution in backtest (optionally bounded whole-book deferral on explicit untradability), next-cycle simulation resolution, immediate market-order sizing in live |
| `Position` | frozen position (what the strategy sees): symbol, side, entry_price, quantity, unrealized_pnl |
| `PositionState` | mutable position (engine-internal): tracks periods_held, entry_commission, entry_slippage, entry_tax, total_entry_cost |

### Execution layer

| Type | Description |
|------|------|
| `Fill` | fill report: price, quantity, commission, slippage, tax |
| `OrderRequest` | live broker request: client id, canonical + venue symbol, side/quantity, position effect, market or limit, submission time, time_in_force (resolved to `ioc`/`day` by order type when unset), and the decision reference price that implementation shortfall is measured against |
| `PositionRequest` | broker-neutral live reconciliation identity: canonical + venue symbol, currency, multiplier, and concrete routing fields |
| `ExecutionReport` | normalized live state: submitted/accepted/partial/cancel_pending/filled/cancelled/rejected plus confirmed execution facts, or a placement refusal's reason; no slippage cost, since the fill price already embeds it |
| `TradeResult` | completed trade: full entry/exit info + PnL + periods_held |
| `TradePnL` | PnL breakdown: gross_pnl, net_pnl, commission, slippage, tax |
| `CostModel` | cost model (frozen): multiplier, commission (commission_per_contract × qty + commission_rate × notional, floored at min_commission per trade), slippage (slippage_rate × notional + slippage_ticks × tick_size × qty × multiplier), tax, volume_impact_ticks (extra ticks at 100% bar participation, default 0 = off); costs only, no margin |
| `MarginSpec` | an instrument's margin (frozen, `librae/core/margin.py`): basis (`rate` of mark notional or `per_contract` amount), `MarginTerms` (initial, maintenance) by `effective_at`, and for the rate basis optional notional brackets (`MarginBracket`: cap, max leverage, maintenance rate and amount); see [Account margin](../guides/engine-usage/accounts-and-margin.md#account-margin) |
| `ExecutionPolicy` | run-wide default fill field, liquidity caps, the feature window and readiness history, and optional local live-order timeout |
| `RiskPolicy` | optional engine-level position, exposure, drawdown, order-notional, and live limit-price controls |
| `RuntimePolicy` | sim/live polling cadence, reconciliation cadence, and market-data worker count; excluded from execution identity |

### Output layer

| Type | Description |
|------|------|
| `BacktestOutput` | run metadata, one account's performance, currency-labelled order events, optional position/allocation snapshots, and the run's execution facts |
| `ExecutionFacts` | how much of a backtest rests on cost and financing assumptions (traded value priced with market-default costs, spot shorts held without a borrow rate); logged with the run, not yet stored in the database |
| `TabularArtifact` | versioned manifest plus logical DataFrames for caller-selected local serialization |
| `AccountPerformance` | one account's currency, initial cash, final equity, net PnL, equity curve, and metrics |
| `RunMetadata` | run_id, strategy, symbols, timeframe, mode, data source, and start/end/run timestamps |
| `StrategyMetrics` | generic period-return, trade, risk, cost, turnover, exposure, and concentration metrics |
| `PositionEventRecord` | position lifecycle event (open/add/reduce/close); commission/slippage/tax belong only to that execution, while close/reduce records also persist their prorated entry costs for exact KPI refresh |
| `EquityCurvePoint` | per-event equity, return, drawdown, gross/net exposure, concentration, and turnover |
| `PositionSnapshotPoint` | per-bar position quantity, signed market value, and realized weight |
| `AllocationSnapshotPoint` | per-event target weight, achieved weight, and drift for one symbol |

### Shared functions

| Function | Description |
|------|------|
| `simulate_fill(intent, price, available_margin, cost_model, initial_per_unit=...)` | build a deterministic simulated fill; an unsized intent is sized to available margin at `initial_per_unit` |
| `calc_equity(cash, positions, ...)` | calculate mark-to-market equity and the immutable strategy snapshot |
| `execute_order_intents(intents, ...)` | deterministic simulated intent matching; also reused on a copy for live request sizing |
| `execute_portfolio_weights(targets, ...)` | deterministic weight sizing and reduce-then-add planning |
| `apply_execution_fill(...)` | apply an externally confirmed price/quantity/cost/timestamp without re-simulating it |
| `close_position(pos, exit_price, cost_model, spot=...)` | close-out PnL + wallet-balance proceeds |
| `summarize_performance(period_returns, ...)` | selectable full-sample metrics over caller-aligned return columns; no annualization |
| `compute_performance_series(period_returns, ...)` | selectable return, wealth, cumulative-return, and drawdown paths |
| `queue_market_exit_all(positions, reason=...)` | queues completed-bar risk decisions for the next observed open |
| `liquidate_all(positions, bars, ts, ...)` | liquidity-aware terminal close under the documented end-of-run convention |
| `execute_contract_switches(...)` | backtest and sim's roll: on a rolled symbol's switch bar, its market exits fill on the expiring contract, the rest rolls, and its priced intents are skipped ([rolling a position](../guides/engine-usage/instruments-and-futures.md#rolling-a-position-on-the-schedule)); live queues the same orders before the bar and sends them at its start |
| `scale_into_position(pos, fill, cost_model)` | add to a position in the same direction (weighted-average entry) |
| `reduce_position(pos, closed_qty)` | pro-rate position state after a partial close |
| `calc_trade_pnl(...)` | single-trade PnL breakdown |
| `closed_trades(position_events, financing_cash_flows)` | the closed trades `StrategyMetrics` counts, with their costs and financing, as a DataFrame |
| `compute_all(equity_values, timestamps, trades, ...)` | dependency-light performance calculation |
| `side_multiplier(side)` | `"long"` → +1.0, `"short"` → -1.0 |

## Design decisions

- **Primitive signature**: `compute_all()` accepts `Sequence[float]` / `Sequence[datetime]` rather than depending on `BacktestResult`, so the live engine can call it directly too.
- **One closed-trade list**: the backtest summary, `refresh_performance()` and the console all count trades through `closed_trades()`, built from stored position events and financing payments, so the in-memory and refreshed `strategy_performance` cannot drift apart. It is derived on demand; no trade table is kept. A trade held across sim runs that continue one another counts in the run that closes it, with the costs and financing it had accrued before; an order group with exits in two runs counts as one trade in each (`timescale_reader.derive_closed_trades()`).
- **Optional integrations, caller-owned reporting**: core metrics use NumPy;
  exchange calendars, CLI YAML, DB, broker, and notification dependencies are
  loaded only by their opt-in features. `librae/core/metrics.py` computes
  (DataFrames/primitives, no chart dependency); charting and HTML reports on
  top of that are not a librae feature. See `examples/trade_report.py` for the
  caller-owned pattern and
  [Product position and system boundaries](../../architecture.md#product-position-and-system-boundaries).
- **Decision times** ([decision](../decisions/2026-12-10-scheduled-decisions.md)): `ExecutionPolicy.decide_at` sets when the strategy is called apart from the bar timeframe. The times come from `decision_times` in `librae/core/trading_calendar.py`, the bar a decision reads from `decision_bar_start`, and the startup check from `decision_time_problem`, so every mode shares them. The backtest calls the strategy after the decision bar and before the first bar starting at or after T; every other step runs bar by bar. Sim and live call it between events (`_fire_decision_times` in `librae/live/engine.py`) on the newest cached bar by T, its features computed again from the bar cache, which keeps that bar's warmup window, so a restarted run decides as an unbroken one; the checkpoint's `last_trigger_at` keeps each T to one call, and the loop's sleep ends at the next T's wake target.
- **Warmup and readiness** ([decision](../decisions/2026-12-14-backtest-warmup-segment.md)): feature functions read each symbol's last `ExecutionPolicy.warmup_periods` bars in every mode, and no mode decides before every symbol has `ExecutionPolicy.history_periods` bars. A backtest with `config.start` reads the bars before it as that history (`_first_trading_event` in `librae/backtest/engine.py`), as a sim reads the bars it fetches at startup.
- **One feature window across modes**: a backtest with `feature_fn` or `batch_feature_fn` evaluates it at each event on the run's `MarketDataView` limited to `warmup_periods` rows, the window sim and live use, rather than once over the whole history, so features with unbounded memory read the same values in every mode. The per-symbol callback gets the frame sim and live hand it (`ts` index, no `available_at`) and is checked as they check it, and is skipped while the account is halted, as sim skips it. As in sim (see Decision times), it runs on every bar, decision time or not. `Backtest.signals` keeps only the signal columns of the bars that carry an entry or exit signal, the rows sim records, so its memory grows with the signals rather than the bars.
- **PositionState in core**: backtest and live share the same mutable position type, tracking `total_entry_cost` to avoid float drift when scaling.
- **Pre-computed bars**: `_precompute_bars()` converts the DataFrame to a dict-of-dicts once up front, avoiding a per-bar `to_dict()` call in the hot loop.
- **Immutable engine output**: frozen result dataclasses use tuple collections in engine-produced `BacktestOutput`; `Context` and `PortfolioWeights.weights` expose read-only mappings. Mutable `PositionState` remains internal.
- **Cash is the wallet balance** (`cash_notional` in `librae/core/executor.py`): spot exchanges its notional with cash (buying pays it, selling or a short sale receives it); a contract moves only costs, realized PnL on reduce or close, and financing. Equity is cash plus each spot position's signed market value and each contract's unrealized PnL, so `calc_equity` takes each instrument's kind (`is_spot`) beside its cost model. Margin never moves through cash: it is a requirement on equity.
- **Account-level margin** ([decision](../decisions/2026-12-05-account-level-margin.md)): a run is one account whose positions share one margin pool. `librae/core/margin.py` values equity, initial and maintenance margin at one set of marks and one time; backtest, sim and live planning share it. A fully paid spot long requires its market value; every other position its instrument's `MarginSpec` terms in force at that time: TAIFEX's per-contract schedule for TX/MTX/TMF, a declared spec for any other contract, the market's short-sale terms for a spot short. The instrument owns its margin: a run may not replace a registered spec or set margin through cost overrides, and its one choice is a rate-basis contract's `leverage`, which only raises the initial rate; under the venue's notional brackets, a position's maintenance follows its notional's bracket and the leverage caps the notional an entry may reach. A run with a bar before a spec's first terms is refused. An entry is admitted only when its initial margin and costs fit in `available_margin` (equity less initial margin, or less maintenance margin when a position grown past its bracket cap makes that larger) at the execution marks; closes are never blocked. In backtest and sim, an equity point below maintenance queues `liquidation` reductions that bring available margin back to zero after exit costs (margin positions first, worst unrealized PnL first; spot is sold only for the cash left short) and puts the account in margin call until the reductions fill and equity covers maintenance again: entries and adds are skipped as `margin_call`, a whole-book target executes only its reductions, and the strategy's closes still fill, each as far as its bar allows; a close and a queued reduction of the same symbol count toward each other, whichever fills first in the bar (`execute_pending_decision_and_stops` runs each bar's open before its inside). An equity point at or below zero closes every position and halts the account as bankrupt. Live leaves margin calls to the broker, whose liquidation surfaces as a reconciliation mismatch.
