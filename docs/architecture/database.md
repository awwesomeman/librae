# Database

Reference database flows, table and column naming, and the Python helper
conventions. Part of the [architecture](../../architecture.md).

## Contents

- [Optional reference database flows](#optional-reference-database-flows)
- [Database design conventions](#database-design-conventions)
- [Python database helper conventions](#python-database-helper-conventions)
- [Maintenance rules](#maintenance-rules)

## Optional reference database flows

These are optional persistence integrations, not the engine's acquisition
path: the engine never reads market or factor data from the database on its
own. The diagram shows which reference writers fill which tables.

### Who owns which table

A table is Librae's when an engine path reads or writes it: the live runtime's
callbacks and state store, the schema revision gate, or the console. Its definition then sits beside the code that depends on its shape,
so changing either is one reviewed diff. `timescale_init.sql` holds those
tables and nothing else, and
[`test_schema_ownership.py`](../../tests/db_tests/test_schema_ownership.py) fails
when a table has no such reader or writer.

Everything else is the caller's, however many of the caller's projects share
it: collected market data, third-party factors, ingestion coverage
bookkeeping, inventories of what has been collected, a persisted instrument
master (the engine resolves
instruments from `librae.config.symbols`, never from a table),
instrument-specific stores. The caller defines those
tables, migrates them, and writes their read and write functions, then hands
the engine prepared point-in-time data (see
[External market data and factors](../guides/external-data.md)). They may
live in the same database and join to Librae's tables without being defined
here.

`timescale_init.sql` is the *current* schema and stamps its revision; bringing
an existing database to it is the deployment's job, specified by the diff of
`timescale_init.sql` between versions (see
[Schema revisions](../guides/optional-infrastructure.md#schema-revisions)).
A shared deployment's upgrade migrations are applied by the deployment's own
repository, such as the maintainer's data repository; Librae only provides the
current schema and its revision number.

```mermaid
flowchart TD
    subgraph backtest["Backtest result writes"]
        save_signal["save_signal_results()"] --> b_signal_events[("signal_events")]
        save_signal -- store_bars --> b_run_bars[("run_bars")]
        save_signal -- "store_bars, once committed" --> b_effects[("signal_effects<br/>signal_effect_details<br/>signal_strength")]

        save_strategy["save_strategy_results()"] --> b_backtest_runs[("backtest_runs")]
        save_strategy --> b_equity_curve[("equity_curve")]
        save_strategy --> b_position_events[("position_events")]
        save_strategy --> b_funding[("financing_cash_flows")]
        save_strategy --> b_strategy_perf[("strategy_performance")]
        save_strategy --> b_signal_events
        save_strategy -- store_bars --> b_run_bars
        save_strategy -- "store_bars, once committed" --> b_effects
    end

    subgraph live["sim/live real-time writes"]
        callbacks["LiveTrader callbacks"] -- on_position_event --> l_position_events[("position_events")]
        callbacks -- on_financing_cash_flow --> l_funding[("financing_cash_flows")]
        callbacks -- on_signal_outcome --> l_signal_events[("signal_events")]
        callbacks -- on_bar --> l_equity_curve[("equity_curve")]
        callbacks -- on_ohlcv --> l_run_bars[("run_bars")]
        checkpoint["LiveStateStore.save"] --> l_runtime[("execution_runtime_state")]
        checkpoint --> l_orders[("broker_orders")]
    end
```

## Database design conventions

### Table naming rules

| Type | Rule | Example |
|---|---|---|
| Discrete event/record table (each row is one independently-occurring event or record) | plural | `backtest_runs`, `position_events`, `signal_events`, `runtime_events`, `run_bars`, `signal_effects` |
| Domain term for a continuous time series as a whole (each row is one point in the series, but the table name refers to the series itself) | keep the domain's conventional singular term | `equity_curve` |
| Singleton state table (one current snapshot per key) | singular | `execution_runtime_state` |

### Timestamp naming rules

**`ts` is reserved exclusively for a hypertable's time dimension column** (the partition key on `run_bars`/`equity_curve`/`position_events`/`financing_cash_flows`/`signal_events`). For a bar it is the canonical UTC bar start; `available_at` records the earliest safe observation time of that row version and is the causal as-of frontier.
**Every other point-in-time metadata field uses the `_at` suffix**, consistently — even when it's a query range filter parameter, to avoid the same root word being called `ts` in one function signature and something else in another.

| Field | Meaning | Where it appears |
|---|---|---|
| `started_at` | start of a run's data range | `backtest_runs`, `RunMetadata` |
| `ended_at` | end of a run's data range | same as above |
| `run_at` | when the run was executed/created | `backtest_runs`, `RunMetadata` |
| `entry_at` | when a position was entered | `position_events`, `Position`, `PositionState`, `TradeResult`, `PositionEvent`, `PositionEventRecord` |
| `exit_at` | when a trade was exited | `TradeResult` |
| `last_heartbeat_at` | last time the running process reported itself alive | `backtest_runs` |
| `stopped_at` | last time a sim/live process ended on purpose; a heartbeat after it means the run started again; never set for a backtest | `backtest_runs` |
| `available_at` | earliest safe observation time of one bar version; late corrections may be non-monotonic across `ts` | `run_bars`, the `on_ohlcv` bar |
| `observed_at` | wall-clock time a sim/live engine received one bar version, kept by a queued row across retries and restarts; a bar first stored by a restart's re-read carries the restart's time; NULL for bars a backtest stored, which it replayed rather than observed | `run_bars`, the `on_ohlcv` bar |

### Current tables

The tables, columns, keys and hypertables are defined in
[`librae/db/timescale_init.sql`](../../librae/db/timescale_init.sql), which stamps
the revision that [`librae/db/schema.py`](../../librae/db/schema.py) checks; the
files are the source, and this document does not copy them. Each table is one of the
kinds in [Table naming rules](#table-naming-rules).

`backtest_runs.symbols` is a JSON array and is the run-universe SSOT;
`primary_subscriptions` maps that ordered universe to exact raw-data identities,
which with `started_at`/`ended_at` is how a backtest that stored no bars names
the series and range it used. There is
no separate primary-symbol column. Single-asset convenience remains
`RunConfig.symbol` in memory. The table stores `params`, `execution_policy`,
and `risk_policy` in separate JSONB columns so strategy logic, fill
assumptions, and portfolio limits cannot drift into one untyped bag.
`description` holds `RunConfig.description` as given, NULL when unset; every
mode writes it on the same path as `params`.
`config_hash` remains a non-unique configuration identity for analysis.
`backtest_revision` records the caller-owned code/data fingerprint, and the
nullable unique `backtest_cache_key` is the only backtest deduplication
identity. Sim state uses `sim:config_hash`; live state additionally binds the
adapter-observed execution-identity digest. A run's identity, its `mode`
included, never changes (the upsert condition in `write_run_metadata()`), and
the backtest savers store backtest runs only, so no save clears the rows a sim
or live engine recorded.

`signal_events` and the run's `run_bars` are the source facts for
signal-quality analysis, so a backtest feeds the console's Signal charts only
when saved with `store_bars=True`.
Forward return, MFE, and MAE of single signals are derived on demand by
`compute_signal_outcomes()`, one symbol at a time, for local callers and the
console alike, and are not stored. What a backtest's signals add up to, beside
all of its bars, is: see [Signal effects](#signal-effects).

#### Signal inputs

A signal is a name, a direction and a value on some or all bars. `signal_events` holds one row per
value, and `signal_type` says where the direction comes from:

| `signal_type` | From | Direction | Values |
|---|---|---|---|
| `entry`, `exit` | a strategy's `entry_signal` and `exit_signal` columns, in a backtest save and in sim/live alike | the sign: the side of the position it opens or closes, positive for long, negative for short | nonzero |
| `buy`, `sell` | `save_signal_results(..., signal_type=...)`: a signal on its own, with no strategy to trade it | the type | above zero; zero and NaN are no signal |
| `value` | the same, for one that is not yet a rule to buy or to sell, such as an index or a z-score | none | every number, zero and those below it too; only NaN is none |

A `run_id` holds one signal saved with `save_signal_results`: saving again under it, whatever the type
or the bars, first deletes all of the run's signals, `signal_effects` and `signal_strength`. Without
a `run_id` only the rows of the same strategy, symbol, timeframe and period are replaced.

`signal_type` is not what a signal proved good for: a strategy's signal that sizes positions or
filters trades is stored in `entry_signal` too. `signal_value` keeps the value as given. A strategy
that trades both sides stores its short signals as negative values, or the console cannot measure
the two apart. The size of a value is how strong the signal is, in any unit: a strategy that stores
what it decided on instead of 1 and -1, for example `df["entry_signal"] =
df["zscore"].where(df["zscore"].abs() > 1, 0)`, is also told whether its stronger signals did
better, see [Signal strength](#signal-strength).

To record why, a strategy sets the same bar's `signal_inputs` feature column to a dict of the values
the signal was decided from, for example `df["signal_inputs"] = df[["zscore",
"atr"]].to_dict("records")`.

- It is stored as given in `signal_events.inputs` (JSONB); a bar with no dict
  stores NULL, and `timescale_reader.load_signal_events()` reads it back.
- Keep it to a handful of scalars, not windows or series: it is written with
  every signal.
- Values are numbers, strings, booleans or None, under string keys. NaN is
  stored as null; an infinite number or any other value is refused. A
  backtest save raises before writing; sim and live log a warning and store
  that signal without inputs, since an explanation must not stop trading.

#### Signal effects

What price did after a backtest's signals and after every one of its bars, worked out by
[`librae/core/signal_effect.py`](../../librae/core/signal_effect.py) and read back by
[`signal_effects.load_signal_effect()`](../../librae/db/signal_effects.py). The average over
every bar needs every bar, which on millions of them takes a minute rather than a page's second
or two, and a stored backtest does not change, so it is worked out once.

A change over N bars goes from the open of the bar after the signal's to the open N bars on, where
market orders after the closes before them fill, so it holds the gap after the last of the N.

- **When.** The backtest savers measure a run saved with its bars once its own rows are
  committed. A failure is logged and leaves the run whole without these rows. A sim or live
  run goes on, so nothing is stored for it. The console measures those on opening with the same
  `measure_run_signals()`, up to `queries.MOST_MEASURED` bars, in a second or a few.
- **What for.** Each symbol, signal type and, where they can be told apart, side
  (`signal_sides()`), at the numbers of bars later that `lengths_after()` gives: up to twice the
  run's median holding time, 24 at least, and 48 for a run that closed no trade, twice the page's
  default. Every number up to 500 has a row in `signal_effects`; a longer way has 500 evenly
  spaced ones, as neighbours share nearly all their bars and a chart cannot show them apart. Some
  eight to eleven of them, a quarter of the holding time apart where that is 12 bars or more, have
  a row in `signal_effect_details` too. Longer ones are not stored: a reader offers what there is.
- **From when.** From each symbol's first bar the run decided on, as `queries.SIGNAL_SYMBOLS` has it
  too. Where the symbols' bars do not start on one grid, the first equity point is at the time a
  bar was available, and that symbol's first decided bar is the first to be available by then.
- **Missing is not zero.** `load_signal_effect()` gives None where a run has no rows: it was
  saved without bars or before these tables were, or its signals could not be measured, or are
  not yet. Nor are those of a run that traded both ways without storing which way each signal goes:
  their price changes cancel out, and the page says so instead. A measured run without a whole
  window has rows with a `count` of 0 and NULL averages.
- **Consistency.** The rows go with the run (`ON DELETE CASCADE`). A save that writes the run
  again clears them in the transaction that clears the bars they came from, and a measurement is
  stored only while the run is still of the save it was made from, so they are never those of
  other bars. Both tables are read in one statement, so they are of one measurement.

What the Signal page shows of a chosen number of bars, and where it is:

| Figure | From |
|---|---|
| Averages, the share that rose, MFE, MAE and their ratio, of the signals and of all bars, with the interval of the difference of the average, that share and the ratio, or of the signals' own where every bar has one, at each number of bars | `signal_effects` |
| Whether the signals are enough to judge | `effective` |
| Whether every bar has a signal | `count` and `all_count` |
| Signals measured, the first and the last, and why others are not | `count`, `first_signal_at`, `last_signal_at`, `crosses`, `ended`; those in `signal_events` that are in none of these share a bar with another, or came before the first decision |
| Distribution and medians | `range_*`, `median`, `all_median`; `middle` tells the decimals to show |
| Differences over time and their running total, by period and over all | `quarter_*`, added up by `differences_between()`; `early` ones left out. By quarter of an hour, as every time zone in use is whole quarters from UTC; an edge within one is refused |
| Single signals: the list, the price chart | not here: `run_bars` and `signal_events` |

#### Signal strength

What price did after a run's stronger signals and after its weaker ones, and how far it ranged, one
row of `signal_strength` for each symbol, signal type, side and number of bars later, worked out by
[`librae/core/signal_strength.py`](../../librae/core/signal_strength.py) and read back by
[`signal_strength.load_signal_strength()`](../../librae/db/signal_strength.py). It is measured,
stored, replaced and deleted with `signal_effects`, over the same windows, and at the numbers of
bars that have a row in `signal_effect_details`.

- **What for.** The signals of one type and side, as in `signal_effects`, that differ in size
  (`is_graded()`). Buys are compared with buys and sells with sells: each may come from a rule of
  its own, on a scale of its own, so one side can have rows and the other none. A run that traded
  both ways without storing which way each signal goes has none. Nor have exits: their size is no
  forecast of price.
- **Strength.** The size of the value, so a sell of -3 is stronger than one of -1. The price changes
  keep their sign, so a sell that is worth something is followed by a larger fall the stronger it
  is. A `value` is taken as it is, from the lowest to the highest.
- **Missing is not zero.** `load_signal_strength()` gives None where a run has no rows. The console
  then tells by the signals whether they have a strength, and measures it on opening with the same
  `measure_run_strength()`, up to `queries.MOST_MEASURED` bars.
- **What it holds.** The slope of the change on the strength, per standard deviation (`spread`) of
  it; the out-of-sample R², and how it added up (`gained`, at up to 500 of the forecasts); and the
  averages by level of the strength (`level_*`), from the weakest up, with the average bar's
  (`usual`), of the change and of the range (`*_range`): the highest price in the window less the
  lowest, over the first open. The range is measured of a `value` alone, and its columns are NULL
  for the others. Each `*_error` is half a 95% interval.

### Handling quantity ambiguity

When one record holds both values, distinguish:

- `fill_quantity` — the quantity filled in this event
- `remaining_quantity` — the remaining position size after the event

Types with only one quantity keep the name `quantity`.

### Scalar counts are never plural

Use `periods_held` for the scalar number of bars a position was held.

### Return-rate naming

`period_return`: the return for each observation, not tied to any specific
frequency word. A timeframe can be 1h, 4h, 1d, or caller-defined, so the name
must not imply a daily or annual convention. A backtest equity curve's first
point has no earlier equity, so its `period_return` is `None` (SQL `NULL`).

## Python database helper conventions

Exact prefix definitions live beside the implementation in
[`timescale_writer.py`](../../librae/db/timescale_writer.py) and
[`timescale_reader.py`](../../librae/db/timescale_reader.py). Writer helpers
distinguish single-table writes, partial updates, multi-table saves, and
aggregate refreshes. Reader helpers distinguish small
lookups, DataFrame loads, and derived results.

A call to a server that stops answering ends on the connect, TCP and keepalive
bounds every pooled connection carries
([`librae/db/__init__.py`](../../librae/db/__init__.py)) rather than on the OS TCP
retries; none fires while the server answers, and a DSN that sets one keeps
its own value. On an OS without `TCP_USER_TIMEOUT`, such as macOS, a query the
server never acknowledges still waits out the OS retransmission limit. The
live state store and the reference live callbacks also bound each
transaction's statements and idle time, because the engine waits on them in
its loop; the KPI refresh bounds only its upsert, since its reads cover the
whole run. The store raises a timeout or lost connection as
`StateStoreUnavailableError`, so the engine never takes it for a refused order
row. Other callers get no statement bound, since a backtest or bulk load may
run long statements. Lease connections stay outside the pool with only their
connect bounded, so a short outage cannot end a lease's session on the client
while the server keeps its lock.

Backtest and signal-result persistence serialize writers for the same
non-null `backtest_cache_key` with a transaction-scoped PostgreSQL advisory
lock. After taking the lock, a normal duplicate writer skips the complete run
without writing partial child rows; one that asks to store bars is refused
instead when the canonical run keeps none. An explicit force recompute deletes and
replaces the prior canonical run for that cache key in the same transaction,
so rollback restores the prior run if the replacement fails. A null key means
cache reuse is disabled and does not serialize otherwise equal configurations.

`write_run_bars()` stores rows under one run and one complete
`MarketDataSubscription`, and validates bar starts and `available_at` against
the provable completion floor. A version is `(ts, available_at)` with the
bar's values, since a source can revise a closed bar without moving its
`available_at`. Each is stored once, and a repeat keeps the first
`observed_at`, so a replayed delivery cannot move when a version was received.
A correction is a new row beside the version it corrects. Each row says when
the engine received that version, so the versions a decision read are, per
bar, the latest received before it; readers that want one row per bar take the
one received last (`load_run_bars()`, the console).

## Maintenance rules

1. Update this document with every table or column change. Keep exact helper
   prefixes in the reader and writer module docstrings.
2. Apply the quantity and timestamp naming rules consistently.
3. Record a changed naming rule in `docs/decisions/`, then keep only the new
   current state here.
