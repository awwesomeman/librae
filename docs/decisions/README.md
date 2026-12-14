# Decision records

Architecture decision records (ADRs): why a choice was made at the time it
was made. Each file preserves the view of its date; a later record supersedes
an earlier one rather than rewriting it, and the current behavior is in
[`architecture.md`](../../architecture.md) and the [guides](../README.md). The
March and April 2026 records are in Chinese and predate the current layout;
read them as history.

## Run contract, naming and packaging

- [Core tooling and schema](2026-03-06-core-tooling-and-schema.md)
- [Run contract and metadata SSOT](2026-07-28-run-contract-ssot.md)
- [Strategy, decision, and execution naming](2026-07-28-strategy-decision-execution-naming.md)
- [Integration discovery and packaging](2026-07-30-integration-discovery-and-packaging.md)
- [Strategy folder convention](2026-03-28-strategy-folder-convention.md)
- [Platform architecture and Signal Engine](2026-03-26-platform-architecture.md)
- [One run owns one account and one execution venue](2026-09-09-one-run-owns-one-execution-venue.md)
- [A strategy version is the image plus the strategy's settings](2026-12-10-strategy-version.md)
- [Keep strategy instances outside the runtime checkpoint](2026-09-08-strategy-instances-are-not-checkpointed.md)
- [One strategy definition runs backtest, sim and live](2026-12-14-one-strategy-spec-for-every-mode.md)

## Backtest engine and metrics

- [Backtest engine refactor](2026-03-27-backtest-engine-refactor.md)
- [Backtest performance optimization](2026-03-26-backtest-performance-optimization.md)
- [Backtest engine and data layer optimization](2026-04-01-backtest-engine-optimization.md)
- [Performance metrics standard](2026-03-26-performance-metrics-standard.md)
- [Session calendar and intraday ADV](2026-07-28-session-calendar-and-intraday-adv.md)
- [Intrabar ambiguity defers the fill](2026-09-07-intrabar-ambiguity-defers-rather-than-aborts.md)
- [Financing cost has no off switch](2026-08-24-financing-cost-has-no-off-switch.md)
- [Account-level margin](2026-12-05-account-level-margin.md)
- [A backtest reads the bars before its start as warmup](2026-12-14-backtest-warmup-segment.md)

## Execution, rebalancing and groups

- [Grouped decisions do not wait across periods](2026-08-05-grouped-decisions-no-engine-side-waiting.md)
- [Group identity enforced at plan time](2026-09-07-group-identity-enforced-at-plan-time.md)
- [Grouped close legs and loud preflight](2026-09-07-grouped-close-legs-and-loud-preflight.md)
- [Bounded rebalance residual slicing](2026-09-04-bounded-rebalance-residual-slicing.md)
- [Bounded whole-book rebalance deferral](2026-09-04-bounded-whole-book-rebalance-deferral.md)
- [Executable quantity and execution equity](2026-09-08-executable-quantity-and-execution-equity.md)
- [Live rebalance replans from fresh facts](2026-09-08-live-rebalance-replans-from-fresh-facts.md)
- [Futures positions roll in the engine](2026-12-10-engine-futures-roll.md)
- [When a strategy decides is set apart from its bar timeframe](2026-12-10-scheduled-decisions.md)
- [Market adapter and hub abstraction](2026-03-26-market-adapter-architecture.md)

## Database and data storage

- [Database schema optimization](2026-03-31-database-schema-optimization.md)
- [DB schema consolidation](2026-04-02-db-schema-consolidation.md)
- [OHLCV moves to TimescaleDB](2026-04-01-ohlcv-migrate-to-timescaledb.md)
- [TimescaleDB port binding is configurable](2026-03-30-tsdb-bind-configurable.md)
- [Split database admin, application, and dashboard roles](2026-07-28-postgres-least-privilege-app-role.md)

## Console and dashboards

- [Dashboard architecture](2026-03-25-dashboard-architecture.md)
- [Dashboard data scope](2026-03-26-dashboard-data-scope.md)
- [Signal Monitor dashboard review](2026-04-02-signal-monitor-dashboard-review.md)
- [Order detail panel research](2026-04-04-order-detail-panel-research.md)
- [Grafana port binding is configurable](2026-07-28-grafana-bind-configurable.md)
- [The account overview is a separate dashboard](2026-09-07-account-overview-is-a-separate-dashboard.md)
- [A Streamlit console replaces the Grafana dashboards](2026-11-10-streamlit-console-replaces-grafana.md)
