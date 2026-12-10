# Documentation index

The root [README](../README.md) is the project entry point; this directory
holds task-oriented guides and engineering history. Read the docs that
describe current behavior first — go into [`decisions/`](decisions/README.md)
only when you need the reasoning behind a decision. `plans/`, `research/` and
`spikes/` are history: they may be in Chinese, are not maintained, and are
excluded from the documentation checks.

## Start here

| Need | Doc |
|---|---|
| Install Librae or set up a local dev environment | [Getting started](getting-started.md) |
| Run a complete strategy | [Examples](../examples/README.md) |
| Understand execution semantics and system design | [Architecture](../architecture.md) |
| Prepare backtest data, configure a run, set up futures bars and costs | [Engine usage](guides/engine-usage.md) |
| Compare strategies, benchmarks, and backtest results | [Performance analysis](guides/performance-analysis.md) |
| Analyze a signal's forward outcomes | [Signal outcome analysis](guides/signal-outcome-analysis.md) |
| Check whether a strategy is ready for the next execution stage | [Strategy readiness checklist](guides/strategy-readiness.md) |
| Wire up broker market data or third-party factors | [External market data and factors](guides/external-data.md) |
| Set up the DB, the monitoring console, a broker, or a deployment | [Optional infrastructure](guides/optional-infrastructure.md) |
| Operate a live deployment: alerts, halt and recovery, backup, secrets | [Operational runbook](guides/operational-runbook.md) |
| Find why a design choice was made | [Decision records](decisions/README.md) |
| Change Librae itself: setup, doc and commit conventions | [Contributing](../CONTRIBUTING.md) |

## Document types

| Location | Purpose | Maintenance rule |
|---|---|---|
| [`../architecture.md`](../architecture.md), [`architecture/`](architecture/data-ownership.md) | Current system state and design contract; the root file holds the policies and boundary, `architecture/` the topic pages | Updated alongside the code whenever behavior or structure changes |
| `guides/` | Task-oriented guides for users and operators | Commands must stay runnable; deep detail links out to a reference |
| [`decisions/`](decisions/README.md) | Architecture decision records (ADRs), indexed by topic | Preserve the view at the time; supersede rather than rewrite history |
| `plans/` | Implementation plans and working notes | History; not maintained |
| `research/` | Research notes and technical investigations | History; not maintained |
| `spikes/` | Time-boxed experiments and framework evaluations | History; promote conclusions with lasting impact into `decisions/` |

## When docs disagree, what wins?

1. Tests and the current code define actual behavior.
2. [`architecture.md`](../architecture.md) describes the intended system
   state.
3. `guides/` describe how to accomplish a task under that state.
4. `decisions/` explain why a choice was made at a point in time.
5. `plans/`, `research/`, and `spikes/` are historical input, not an API
   guarantee.

Operational experience (bugs, root causes, fixes) goes into the guide that
owns the procedure, or into a commit message, not into a separate log.

This ordering keeps the root README concise while still giving deeper
information a clear entry point.
