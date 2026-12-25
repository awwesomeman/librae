# A strategy version is the image plus the strategy's settings

Date: 2026-12-10
Status: Accepted

## Contents

- [Context](#context)
- [Mainstream practice](#mainstream-practice)
- [Decision](#decision)
- [Implementation plan](#implementation-plan)
- [Alternatives considered (not adopted)](#alternatives-considered-not-adopted)
- [Consequences](#consequences)
- [Sources](#sources)

## Context

A strategy name collects backtest, sim and live runs, and nothing tells a reader
which of them ran the same code and settings, or what differs between two.

- `RunConfig.config_hash` covers the environment as well as the strategy: mode,
  start, end, account (including `initial_cash`), data source and broker. It is
  the backtest cache key (`build_backtest_cache_key`) and the sim and live
  checkpoint key (`{mode}:{config_hash}`), so a backtest and a sim of the same
  strategy never share it.
- `backtest_runs` stores no code identity common to all modes. The image ID
  already exists: `deploy/trade.sh` takes it from `docker image inspect` and
  passes it to sim and live as `--runtime-revision`, the container carries it as
  the `io.librae.runtime_revision` label, and the live checkpoint stores it.
- A sim whose image changes but whose config does not restores its checkpoint
  and keeps writing to the same run, because `_restore_state` compares the
  runtime revision only outside simulation. Live refuses to start.
- A developer's backtest cannot reach the shared database: developers hold no
  write role, and a backtest that a strategy runs through its own script rather
  than the librae engine writes nothing.
- The console picks a run per mode and shows one run's settings at a time.

## Mainstream practice

- The QuantConnect API creates a backtest and a live algorithm from the same
  project and compile ID, with parameters as a separate field; live also names
  the LEAN version that runs it [1].
- MLflow Tracking records params, metrics and tags per run, the source commit as
  the system tag `mlflow.source.git.commit`, and compares runs side by side [2].
- NautilusTrader identifies a config by the SHA-256 of its serialized JSON [3].
- The OCI image annotations name the packaged source revision
  (`org.opencontainers.image.revision`) [4].

Common to these: a version is a code identity plus the parameters, recorded
apart, and runs are compared by their parameter differences.

## Decision

### 1. What a version is

`strategy_version(config, code_revision)` is a function, not a `RunConfig`
property. It returns the hash of `code_revision` and `version_settings`, and
NULL when `code_revision` is NULL; such a run is shown as *Unversioned*.

**Code: `code_revision` is the image ID**, the one value `trade.sh` already
computes. Sim and live receive it as the existing `--runtime-revision`; no new
parameter is added. A backtest receives it as `--backtest-revision`. A run
outside a container, such as a dirty local checkout, passes no revision and is
unversioned; nothing reads git automatically. A caller that wants a version
passes one, for example `--backtest-revision "$(git rev-parse HEAD)"`.

The image ID rather than the manifest's `repo@sha256` reference, because the
deployment tooling already compares the container label against the image ID to
decide a redeploy, the live checkpoint compares the same value, and one build
has one image ID whatever its tag or repository. The cost is that a person
reading a manifest digest has to resolve it to the image ID
(`docker buildx imagetools inspect`); the console's hover text says how.

**Settings: `version_settings`** is the dict that is hashed: the canonicalized
`config_hash` input with the run's environment removed.

- Removed: `mode`, `start`, `end`, `data_source`, `broker`, the whole `account`
  (including `initial_cash`); per symbol in `instrument_overrides`, `broker`,
  `data_source` and `data_adapter`; `execution.live_order_timeout_seconds`.
- Kept: strategy name, symbols, optional and auxiliary subscriptions, timeframe,
  market, session mode, calendar, params, cost and symbol cost overrides, the
  remaining instrument overrides (`instrument_type` and `venue_symbol` choose
  the market traded, such as spot or perpetual), the rest of `execution`, and
  `risk`.

`initial_cash` stays out because live capital may differ from a backtest's,
and returns remain comparable under proportional sizing. The removed fields are
shown beside the version, not hidden.

`config_hash` does not change: it remains the cache key and checkpoint key.
`strategy_version` uses the same canonicalizer.

### 2. One run has one version

- The sim state key stays `sim:{config_hash}`. When a sim restores a checkpoint
  whose runtime revision differs from its own, it starts a new `run_id` and
  overwrites the checkpoint; the old run's history stays in the database. The
  checkpoint already holds the revision, so its state schema version does not
  change. Live is unchanged and still refuses.

  *Amended 2026-12-23:* the new run continues the old one's account instead of
  starting from the configured cash. An image change says nothing about the
  account, and starting over left the old run's positions open for good and
  the new run without them.
  - The new run restores the checkpoint as a restart would, under its own
    `run_id` and revision: cash, positions, pending decisions, bar and funding
    watermarks, drawdown peak and halt. It therefore works through bars missed
    while the sim was down, and ends where a sim that kept its image would.
  - A halt is kept, since it is about the account; the new run announces it
    (*Halt Carried Over*) and waits for an operator's reset.
  - The link is the new run's `state_recovered` event, whose `detail` gains
    `continued_from` (the old run), `opening_equity` (the equity taken over) and
    where the old run ends: `event_sequence` (the last of its fills the
    checkpoint holds), `last_point` (its last equity point) and `financing_from`
    (the first payment time not held, by kind and symbol). It is written
    before the new run's first checkpoint, and a start that cannot write it
    fails and leaves the old checkpoint for the next one. No table changes.
  - The old run ends at the checkpoint. Rows it wrote after that one, such as
    those of the bar a failing strategy halts on, are not in the account taken
    over, and the new run writes them again. A restart of the same run writes
    them under the same keys; under a new `run_id` they would stand twice. So the
    link's own transaction deletes the old run's later fills, financing payments and
    equity points, and makes its last point the equity taken over; `detail`
    keeps the counts under `removed`. Only a sim's hand-over does this, only to
    the run it continues. Then the old run's `strategy_performance` is
    recomputed. All of it comes before the first checkpoint, so a start that
    dies on the way is done again by the next.
  - The new run's equity curve opens with the equity it took over, written in the
    link's transaction, so no link stands without it. It is stamped a microsecond
    before the bar that equity is of: the new run decides that bar again when
    another symbol's comes late, and the point it then writes must not replace
    the opening one. Its `strategy_performance.net_pnl` counts from
    `opening_equity`; `initial_cash` stays the configured cash. A run that
    continues none is measured from its configured cash, as before.
  - The runs' P&L, fills, costs and financing thus add up to the account's, with
    no rule for the reader. An exit counts in the run that makes it, with all
    the costs and financing its position had accrued, so a trade that crosses
    runs counts once. The exception is an order group whose exits fall in two
    runs, such as one reduced before the image change and closed after it: it
    is one trade in each, of that run's exits, and the number of trades adds up
    to one more than the account's.
  - One case leaves a financing payment in both runs: an order group fills on a
    bar the checkpoint holds as flat, once another symbol's late bar arrives, a
    settlement falls inside that bar, and the process dies before the next
    checkpoint. The checkpoint does not say whether a flat bar was charged, so
    what the old run wrote for it stays. Financing then counts that payment
    twice; P&L, which is taken from the equity curve, does not.
  - Signals, bars and other runtime events are not cut: the bar decided again
    has them in both runs. They record what each run saw and did, and add up to
    nothing.
  - The state schema version still does not change: the checkpoint has the same
    fields with the same meaning, whichever run wrote it. A bump would make
    every sim refuse its checkpoint at the very redeploy that brings this in.
  - A checkpoint this build cannot read, or that fails its checks, is still
    refused, and the message names the cash and positions `--reset-state` would
    drop: giving up a position is an operator's decision.
- `strategy_version` and `code_revision` are immutable once written: the upsert
  in `write_run_metadata` adds both to its `IS NOT DISTINCT FROM` conditions, so
  writing the same `run_id` with different code is refused rather than
  overwritten.

### 3. Schema

`backtest_runs` gains:

- `strategy_version VARCHAR(32)`, `version_settings JSONB`, `code_revision TEXT`;
- `CHECK (version_settings IS NULL OR jsonb_typeof(version_settings) = 'object')`;
- `CHECK ((strategy_version IS NULL) = (code_revision IS NULL))`;
- an index on `(strategy_name, strategy_version)`.

The integrity check at the end of `timescale_init.sql` covers the three columns
and two constraints. Existing rows stay NULL; nothing is backfilled. The
`params`, `execution_policy` and `risk_policy` columns stay.

These columns and `position_events.contract` from
[Futures positions roll in the engine](2026-12-10-engine-futures-roll.md) land
in one schema revision, 14 to 15, in one PR.

### 4. Console

- The Strategy page shows a short version code beside each run and in the run
  selector, with the full version and `code_revision` on hover, or
  *Unversioned*.
- Comparing two runs shows only the fields that differ: `code_revision` first
  when it differs, then the flattened `version_settings`; the environment
  fields (mode, range, data source, broker, account, removed overrides) in a
  separate table beside it.

### 5. How a developer's backtest reaches the shared database

By request: a developer opens an issue naming the image, strategy and range,
and the platform maintainer runs `trade.sh backtest` on the deployment host
with the same image and the platform's credentials. Because the image is the
one a sim runs, the versions match by construction.

- `trade.sh backtest <strategy> --image <ref> --start <date> --end <date>
  [--config] [--credentials]... [--memory <size>] [--force]` runs `docker run
  --rm` with `--mode backtest --backtest-revision <image ID>`, without restart
  policy, readiness, halt or notifications. `--start` and `--end` are accepted
  for backtest only; sim and live refuse them.
- After the run it checks, inside the image, that `backtest_runs` has the row
  whose `backtest_cache_key` is this run's (config hash, which includes the
  range, plus image ID), and fails otherwise. A cache hit passes; an image whose
  backtest path writes nothing fails.
- `check-image` accepts mode `backtest` without an account, currency or
  description, and still checks the librae version and the strategy module.
- A repeated request is a cache hit; `--force` reruns after a data correction.
  The data is whatever the market data store holds at `run_at`; no data
  snapshot digest is kept.
- A backtest that does not run through the librae engine, such as a strategy's
  own backtest script, cannot be shown; it moves to the engine first, passing
  `backtest_revision` and `replace_existing` to `save_strategy_results` with
  `store_bars=True` so the console can draw prices.

### Not now

- A backtest entry in the deployment manifest; revisit when requests are
  frequent.
- Requiring a same-version backtest in a sim or live deployment PR.
- A console "Versions" section grouping every run of a strategy by version.
- Performance overlays, parameter sweep views, comparing two strategies.

## Implementation plan

Each PR merges on its own; deployments pin a librae revision, so a merge
changes no running host.

1. **Schema** (`feat(db)!`). The columns and constraints above together with
   `position_events.contract`, schema revision 15, and
   `REQUIRED_SCHEMA_REVISION=15` in `trade.sh`. Independent review, as a schema
   change.
2. **Version and sim new run.** `strategy_version()`, `version_settings`,
   writing both in all three modes, the immutable upsert, and a sim starting a
   new run on a changed runtime revision. Tests: changing only mode, range, data
   source, broker, `initial_cash` or `live_order_timeout_seconds` keeps the
   version; changing params or the revision changes it; the same `run_id` with
   another revision is refused; a sim restored under another revision starts a
   new run. Independent review, as it changes what the engine writes.
   *Amended 2026-12-23:* that new run continues the account (above). The
   engine and what it writes come first; the console reads the link in a PR of
   its own, and shows the linked runs as one account.
3. **Console.** Version code and the settings difference, with a preview first.
4. **`trade.sh backtest`.** The runner accepts `--start` and `--end`, so
   `DEPLOY_PROTOCOL` moves to 1 and `trade.sh backtest` alone requires it;
   `start` and `check-image` keep their required protocol, so existing sim and
   live images still deploy; the image check accepts backtest; the write check
   above. Independent review, as a `deploy/` change.

Outside librae: the data repo migrates existing databases (`ADD COLUMN`,
constraints, index), which is DDL on a production database and needs the
maintainer's approval; the migration is applied before the console of PR 3 is
deployed, since its queries read the new columns. The deployment repo then pins
the new librae and documents how to request a backtest; its sim and live
images keep deploying, and a strategy repo rebuilds its image on the new
librae before its first `trade.sh backtest`.

Follow-up to step 4: `DEPLOY_PROTOCOL` moves to 1, but only `trade.sh
backtest` requires it (`REQUIRED_BACKTEST_PROTOCOL`); `start` and
`check-image` keep requiring 0, so pinning the new Librae in the deployment
repo refuses none of the images sim and live already run, and only a backtest
needs an image rebuilt on it. The write check also requires the run's last bar
inside the window and, under `--force`, a run other than the one saved before.
The runner's `--start` and `--end` also require each other and an increasing
window; a backtest with auxiliary subscriptions is
refused before it runs unless `--no-db`, and a frame without `entry_signal`
saves no signals instead of failing. The `check-image` command keeps its sim
and live arguments; `trade.sh backtest` runs the same checks with mode
`backtest`. The write check also requires `run_bars` for every symbol.

## Alternatives considered (not adopted)

- **Change `config_hash` to exclude the environment.** It is the cache key and
  the checkpoint key; changing it would invalidate caches and orphan sim and
  live checkpoints for no gain over a separate value.
- **The manifest's `repo@sha256` reference as the code identity.** The
  redeploy decision and the live checkpoint compare the image ID; a second
  identity would have to be kept consistent with it.
- **Include `initial_cash` in the version.** A live account sized differently
  from its backtest would never match its own backtest.
- **A sim keeps one run across images.** Its record would mix two programs
  under one run, which is the ambiguity the version exists to remove.
- **Leave the old run's rows past its checkpoint and have readers skip them.**
  Every reader of an account would need the rule, and one without it counts a
  bar twice.
- **Copy the open positions into the new run as fills at the hand-over.** Each
  run would then read whole on its own, but the tables would hold fills that
  never happened, and the trade's costs and holding time would be split or
  counted twice.
- **Developers upload backtest results.** librae has no export or import
  format, and an uploaded result cannot be checked against an image.
- **A write role for developers.** It breaks the rule that only the platform
  writes, and `save_backtest_output` with `replace_existing` deletes the
  existing run first, so one developer could remove another's.

## Consequences

- Runs written before the migration, and runs without a revision, show as
  *Unversioned*.
- A sim's record splits at each image change; the versions tell the runs
  apart. *Amended 2026-12-23:* its account does not: each run continues the one
  before, so a figure of one run covers that image's period only, and the
  account's is the sum over the linked runs.
- Backtests on the deployment host share it with the database and the sims;
  `--memory` bounds each one, and they run one at a time.
- A strategy repo whose backtest bypasses the engine has no backtest in the
  console until it moves to the engine.

## Sources

Read in the original when this record was written.

1. QuantConnect API reference, Create Backtest and Create Live Algorithm,
   https://www.quantconnect.com/docs/v2/cloud-platform/api-reference
2. MLflow documentation, MLflow Tracking,
   https://mlflow.org/docs/latest/tracking.html
3. NautilusTrader v1.220.0, `nautilus_trader/common/config.py`
   (`NautilusConfig.id`), https://github.com/nautechsystems/nautilus_trader
4. OCI image-spec, `annotations.md`,
   https://github.com/opencontainers/image-spec/blob/main/annotations.md
