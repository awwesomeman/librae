# Architecture & Naming Conventions

> **Purpose**: this is the living current-state architecture. Historical
> rationale stays in `docs/decisions/`.
>
> **Scope**: the compatibility and failure handling policies, the product
> boundary, data acquisition and ownership, broker adapter design, engine
> layering and core types, run configuration, and the database conventions
> (naming, tables, access helpers). The optional monitoring console, Docker,
> and VM operations are in `docs/guides/optional-infrastructure.md`; usage
> examples and runtime behavior are in `docs/guides/engine-usage.md`.

## Contents

- [Compatibility Policy Before 1.0](#compatibility-policy-before-10)
- [Failure handling policy](#failure-handling-policy)
- [Product position and system boundaries](#product-position-and-system-boundaries)
- [Detailed design](#detailed-design)

## Compatibility Policy Before 1.0

No downstream compatibility contract is currently declared. Until either
Librae 1.0.0 is released or an interface freeze is explicitly declared, the
repository optimizes for one clear current contract: functional, API,
configuration, persistence-shape, and test contracts may break when that keeps
the code simpler and easier to maintain.

- Keep only the current contract in production code and `tests/`. Update or
  remove stale expectations instead of adding deprecated aliases, dual-format
  parsers, compatibility branches, or migration shims.
- Tests may assert that an obsolete or malformed shape is rejected, but must
  not preserve the obsolete behavior as a supported path. Generate
  non-current-version cases relative to the current serialized version rather
  than maintaining a historical version list.
- Persisted development data and runtime checkpoints may require explicit
  external migration or removal. Never silently default a missing field from
  an older shape. The one exception is a field no writer of a recent
  checkpoint version could hold, which that version loads empty; `state.py`
  names those versions and fields beside `_STATE_SCHEMA_VERSION`.

Breaking is allowed; leaving it unannounced is not. A change that makes
previously accepted input fail — a config that ran, a public call, a persisted
shape — or that changes what a consumer gets back is a breaking change, and
carries `!` in the commit subject plus a `BREAKING CHANGE:` footer naming the
contract and what the consumer changes it to. Downstreams pin commits, so the
footers between two pins are the release notes they read; rewriting a squash
message at merge is the point to ask whether the change rejects input that used
to run.

After either gate, compatibility, deprecation, and migration requirements must
be defined explicitly before further breaking changes.

## Failure handling policy

Chosen by blast radius:

- **Trading correctness** (order sizing/pricing/limits, position/balance
  state, config validation, symbol resolution, persisted financial data
  shape) **fails fast** — raise, never default silently. E.g. the
  compatibility policy above, `prepare_order`'s venue quantity limits
  ([Broker Adapter Design](docs/architecture/brokers.md#broker-adapter-design-libraebrokers)), and
  [Broker API compatibility](docs/architecture/brokers.md#broker-api-compatibility)'s response-shape
  checks.
- **Optional/observability-only paths** (analytics DB writes,
  notifications, reference-data caches) **may degrade, but must log a
  warning** (and alert past a repeated-failure threshold) on every fallback
  or swallowed exception. Reference implementation:
  `_TimescaleCallbacks._write` in `librae/orchestration/live.py`.

An unlogged `except` or silent fallback is a bug either way.

## Product position and system boundaries

Librae is a dependency-light, bar-based strategy engine with two first-class
workflows:

1. deterministic in-memory backtests from caller-prepared point-in-time data;
2. restartable polling runtimes whose live portfolio state changes only from
   broker-confirmed execution reports.

The shared kernel owns strategy decisions, positions, accounting, simulated
execution, risk checks, and result schemas. It deliberately does not own data
vendor ingestion, strategy-specific feature engineering, broker-native product
semantics, infrastructure selection, or operator policy. A caller may use only
the backtest engine, or compose live adapters and optional infrastructure
through explicit constructor injection.

| Layer | Owns | Extension boundary |
|---|---|---|
| `librae/core`, `backtest`, `live` | Canonical bars, strategy decisions, accounting, execution state, risk, results | Documented public types and small call-site protocols |
| Caller/strategy project | Point-in-time data preparation, features, strategy semantics, instrument and cost configuration | Prepared DataFrames, strategy classes, injected callables and adapters |
| Reference integrations | Broker SDKs, TimescaleDB, Telegram, monitoring console, CLI and deployment examples | Optional extras that may be used, replaced, or omitted |

Librae is not a general ingestion platform, streaming/tick engine, broker
abstraction framework, cross-account ledger, or hosted trading platform.
Supporting those concerns would require different clocks, data semantics, and
operational guarantees; they stay outside the kernel until a concrete engine
contract exists. Strict canonical inputs are intentional: extensibility means
normalizing at an explicit boundary, not making the engine guess arbitrary
data or broker shapes.

The dependency direction is:

```
librae/orchestration -> librae public contracts
librae/orchestration -> librae/brokers       -> librae public contracts
librae/orchestration -> librae/db            -> librae public contracts
librae/orchestration -> librae/notifications -> librae public contracts
librae/console       -> librae public contracts + reference DB schema (read-only)
librae/backtest      -> librae/core
librae/live          -> librae/core
librae/core          -> librae/brokers   (venue capability tables only)
```

That last edge runs against the others, so it is stated rather than left to be
discovered. When a run configures a broker, preflight in `librae/core` imports
the venue capability tables from `librae/brokers/capabilities.py`. It exists
because a backtest has no adapter: in live the same table is applied a second
time by the adapter's own order construction, but a backtest that sets `broker`
would otherwise get no venue rules at all, which is the guarantee
[engine-usage.md](docs/guides/engine-usage.md) makes for backtest as well as
live. The import is deferred until a symbol actually resolves to a venue, so a
run with no configured broker loads no adapter module — the boundary a
backtest-only caller relies on. `capabilities.py` holds routing only; each
table is declared next to the adapter that owns the venue knowledge. Removing
the edge would mean the caller supplying the tables, which silently drops the
check for anyone constructing `Backtest` or `LiveTrader` directly.

The read-only console owns its presentation assets and launcher theme defaults
within the optional package. Strategy names group runs for navigation. The
sim and live performance figures and chart group runs by account and mode,
summing each run's change from its own starting equity.
Signal analysis has its own selection and entry point; it does not
require account data. Runtime events belong to the run; financial panels also
require an account. See [Optional infrastructure](docs/guides/optional-infrastructure.md)
for navigation and data availability.

Layering details in `docs/decisions/2026-03-26-platform-architecture.md`
describe the historical decision; this document remains the current source of
truth.

### Integration registration and package ownership

Automatic plugin discovery is not a supported extension boundary. Installing
an integration does not import or register it: caller-owned orchestration
explicitly imports the selected package and passes a factory, callback,
notifier, or state store. An unused integration therefore cannot break
`import librae`, and a selected integration's import or construction failure
stays at the composition boundary.

A strategy declares itself once as a `StrategySpec`; the reference
`run_strategy` runs it in backtest, sim and live, assembling the backtest from
the caller's `HistorySource`
([decision](docs/decisions/2026-12-14-one-strategy-spec-for-every-mode.md)).
Static integration contracts live in `librae.integrations`; the offline
feature checks (look-ahead, and warmup parity between backtest and sim/live)
live in `librae.testing`. Reference implementations live in the regular
`librae.brokers`, `librae.db`,
`librae.notifications`, `librae.orchestration`, and `librae.console` packages.
The distribution exposes only the `librae` top-level namespace. The former
repository-level imports are intentionally unsupported and have no
compatibility aliases. The ownership decision and migration constraints are
recorded in
`docs/decisions/2026-07-30-integration-discovery-and-packaging.md`.

### Public import surface

Applications import from:

- `librae` itself: the names in its `__all__`;
- `librae.testing` and `librae.integrations`;
- the reference integration packages above, plus `librae.config.env`.

Everything else (`librae.core`, `librae.backtest`, `librae.live`,
`librae.config` other than `env`) is internal and moves without notice; a name
an application needs from there is re-exported from `librae` instead.
`tests/test_public_surface.py` lists the names applications import today.

## Detailed design

The design contract continues in topic pages:

- [Data acquisition and ownership boundary](docs/architecture/data-ownership.md):
  who acquires, stores and owns market data
- [Broker Adapter Design (`librae/brokers/`)](docs/architecture/brokers.md):
  Adapter contract, symbol discovery, API compatibility
- [Engine design (`librae/`)](docs/architecture/engine-design.md): Layout,
  execution flow, core types, design decisions
- [Config API](docs/architecture/run-configuration.md): Engine configuration,
  market costs, notifier and callback signatures, CLI and YAML merging
- [Database](docs/architecture/database.md): Reference database flows, table
  and column naming, Python helper conventions, maintenance rules

Repo-wide writing rules for docs and comments live in
[CONTRIBUTING.md](CONTRIBUTING.md#writing-docs-and-comments).
