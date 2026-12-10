# Engine usage and runtime behavior

Concrete usage examples and runtime semantics for the backtest and live
engines: how to call `Backtest`/`LiveTrader`, and the exact behavior of
execution policy, risk controls, funding, reconciliation, staleness
detection, and monitoring. For system boundaries, layering, and the DB
schema, see `architecture.md`.

## Pages

- [Backtest and data inputs](engine-usage/backtest.md)
  - [Backtest](engine-usage/backtest.md#backtest)
  - [Backtest data contract](engine-usage/backtest.md#backtest-data-contract)
  - [Same-symbol multi-frequency inputs](engine-usage/backtest.md#same-symbol-multi-frequency-inputs)
  - [Trade outcome analysis](engine-usage/backtest.md#trade-outcome-analysis)
- [Instruments and futures bars](engine-usage/instruments-and-futures.md)
  - [Declaring an instrument](engine-usage/instruments-and-futures.md#declaring-an-instrument)
  - [Daily futures bars: timestamps, costs and rolls](engine-usage/instruments-and-futures.md#daily-futures-bars-timestamps-costs-and-rolls)
- [Accounts, financing and margin](engine-usage/accounts-and-margin.md)
  - [Account and multi-asset / stock-picking strategies](engine-usage/accounts-and-margin.md#account-and-multi-asset--stock-picking-strategies)
  - [Static candidate universe and point-in-time selection](engine-usage/accounts-and-margin.md#static-candidate-universe-and-point-in-time-selection)
  - [Position financing cash flows](engine-usage/accounts-and-margin.md#position-financing-cash-flows)
  - [Account margin](engine-usage/accounts-and-margin.md#account-margin)
- [Order contracts](engine-usage/order-contracts.md)
  - [Reversing a position](engine-usage/order-contracts.md#reversing-a-position)
  - [Related multi-leg order contract](engine-usage/order-contracts.md#related-multi-leg-order-contract)
- [Execution policy and risk controls](engine-usage/execution-and-risk.md)
  - [Execution policy, risk controls, and portfolio diagnostics](engine-usage/execution-and-risk.md#execution-policy-risk-controls-and-portfolio-diagnostics)
- [Live and sim runtime behavior](engine-usage/live-operations.md)
  - [Reconciliation (live only)](engine-usage/live-operations.md#reconciliation-live-only)
  - [Data readiness and staleness (live and sim)](engine-usage/live-operations.md#data-readiness-and-staleness-live-and-sim)
  - [OHLCV audit delivery](engine-usage/live-operations.md#ohlcv-audit-delivery)
  - [Sim monitoring](engine-usage/live-operations.md#sim-monitoring)
- [Modes, capabilities and defaults](engine-usage/modes-and-defaults.md)
  - [Mode comparison](engine-usage/modes-and-defaults.md#mode-comparison)
  - [Use-case capability matrix](engine-usage/modes-and-defaults.md#use-case-capability-matrix)
  - [Intentional defaults and resiliency fallbacks](engine-usage/modes-and-defaults.md#intentional-defaults-and-resiliency-fallbacks)
