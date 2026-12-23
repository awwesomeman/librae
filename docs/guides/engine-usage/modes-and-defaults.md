# Modes, capabilities and defaults

How backtest, sim and live differ, which use cases each supports, and which
defaults and fallbacks are intentional. Part of the [engine usage
guide](../engine-usage.md).

## Contents

- [Mode comparison](#mode-comparison)
- [Use-case capability matrix](#use-case-capability-matrix)
- [Intentional defaults and resiliency fallbacks](#intentional-defaults-and-resiliency-fallbacks)

## Mode comparison

| | Backtest | Shadow sim (`mode=sim`) | Paper broker (`mode=live`) | Live broker |
|---|---|---|---|---|
| Data source | historical OHLCV | polled OHLCV | broker/vendor OHLCV | broker/vendor OHLCV |
| Decision timing | completed T | completed T | completed T | completed T |
| Execution timing | simulated on eligible T+1 | simulated on eligible T+1 | submit after T decision | submit after T decision |
| Fill truth | raw T+1 bar + `CostModel` | raw T+1 bar + `CostModel` | paper `ExecutionReport` only | broker `ExecutionReport` only |
| Funding truth | supplied timestamped bar observations | settlements from the source's funding history | broker/exchange balance and records | broker/exchange balance and records |
| Non-final order | one-bar intent expires | one-bar intent expires | durable cumulative order lifecycle | durable cumulative lifecycle; optional local timeout/cancel |
| Restart | new run | restore when state is enabled; on another runtime revision, as a new run of the same account | restore and reconcile | restore and reconcile |

## Use-case capability matrix

Use this matrix to select an engine workflow, then apply the
[strategy readiness checklist](../strategy-readiness.md) before
promoting a strategy between research, shadow simulation, broker paper, and
live capital.

| Use case | Backtest | Shadow sim | Paper/live execution |
|---|---|---|---|
| Single asset | Supported research | Simplified bar simulation | Broker-confirmed lifecycle; adapter/account readiness is external |
| Related multi-leg execution | Synchronous `group_id`-tagged OHLCV approximation | Synchronous approximation | Serial per-leg submission; a failed leg cancels its group only, other groups unaffected |
| Portfolio optimization | Strategy-owned optimizer; configured candidate universe with point-in-time eligibility | Simplified sequential basket | Confirmed-fill replanning; sequential and non-atomic |
| Asset allocation | Supported within one account/data-event boundary | Simplified | FX, income, corporate actions, and settlement remain unsupported ledger features |
| Cross-account arbitrage | Separate independent runs; no synchronized engine contract ([why](../../decisions/2026-09-09-one-run-owns-one-execution-venue.md)) | Same | Strategy-owned external orchestration; no shared funding or atomicity |
| Dynamic stock universe | Point-in-time selection within a predeclared candidate superset | Same predeclared universe | No runtime symbol add/remove, subscription changes, or automatic warm-up |
| Short borrow/funding | Timestamped perpetual funding; borrow costs remain upstream | Same funding contract | Broker/account responsibility; no engine borrow/locate ledger |
| Futures roll | Engine roll of a `roll` series on its product's schedule ([how](instruments-and-futures.md#rolling-a-position-on-the-schedule)) | Same | Queued after the last bar before the switch and sent at its start: close, then open, on dated contracts; a leg that does not fill halts |

Daily strategy frequency reduces throughput requirements but not timestamp,
data, order, and restart synchronization requirements. The observed-data event
clock remains the boundary: calendars label supplied bars but do not generate
events.

## Intentional defaults and resiliency fallbacks

The repository-wide fallback rule is: defaults may express an explicit
research convention or preserve transport availability, but may not invent a
financial/execution fact.

- Every fallback must be one of: a documented domain invariant, an explicit
  feature-off state, or a resiliency path that preserves already-confirmed
  state and emits a diagnostic. Missing/invalid configuration and missing
  accounting, risk, position, or execution facts raise an explicit error.
  Catch-and-default behavior at those boundaries is prohibited.
- Direct `Backtest(...)` construction without a config requires a
  `cost_model`; a cost-free run passes `CostModel.zero()` explicitly.
- Direct construction resolves each symbol as `resolve_symbol` does: a symbol
  neither registered nor declared in `instrument_overrides` is refused, and an
  instrument's currency must equal the account `currency` and its multiplier
  the `cost_model`'s. Routing facts a
  backtest does not use (`market`, `data_adapter`) are not required there.
- A registered spot instrument may derive multiplier `1.0`; contract
  multipliers, broker routes, currencies, and unresolved execution prices are
  never guessed.
- The live OHLCV cache may serve the last successfully fetched history after a
  transient fetch error. It does not create a new bar or fill, and staleness
  monitoring remains active.
- Omitting both `can_buy` and `can_sell` is the documented feature-off state
  for side-tradability modeling. Providing only one, a null, or a non-boolean
  value is invalid and never defaults to tradable.
- Optional/not-computable analytics are `None`: period Sharpe with zero sample
  volatility, period Sortino with zero downside deviation, profit factor
  without losses, and payoff ratio without both wins and losses. A zero
  numerator over a valid denominator remains `0.0`. Equity and weighting
  curves must contain finite positive denominators; caller-supplied period
  returns must be finite and greater than `-1`. Invalid inputs fail explicitly
  and are never repaired with an epsilon. Missing OHLCV volume,
  prepared order quantity/limit price, broker fill price/time/fee, or persisted
  runtime facts likewise fail instead of becoming zero or an entry-price proxy.
