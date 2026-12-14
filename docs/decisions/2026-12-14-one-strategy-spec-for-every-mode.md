# One strategy definition runs backtest, sim and live

Date: 2026-12-14
Status: Accepted

## Contents

- [Context](#context)
- [Decision](#decision)
- [Alternatives considered (not adopted)](#alternatives-considered-not-adopted)
- [Consequences](#consequences)

## Context

A strategy's `run.py` handed `run_dispatch` two functions: its own backtest
and a sim/live function that called `run_realtime_generic`. Librae assembled
sim and live; each strategy assembled its backtest: fetching the bars, the
warmup, the features, the `Backtest`, the save. A backtest could therefore
build its own configuration, ignore the requested window, skip saving, bind
its parameters differently from its sim, read other data than its sim, or
compute its features over the whole history while sim computes them on a
window. `trade.sh backtest` caught the first three after the run; nothing
caught the rest.

## Decision

1. **`run_strategy(name, __file__, spec)`** replaces `run_dispatch`. A
   `StrategySpec` holds only what differs between strategies: `build(config)`,
   which returns the strategy and exactly one feature callback (`features` or
   `batch_features`) and is the one place `config.params` is read; an optional
   `history`, the caller's `HistorySource`, without which the strategy runs
   only in sim and live; and the optional adapter injection sim and live
   already took.
2. **Librae assembles the backtest**: the window from `config.start` and
   `config.end`, `ExecutionPolicy.history_periods` bars before it as warmup,
   the cache check, `Backtest` with the feature callback, and the save of the
   result, its signals and its bars. `run_dispatch`, `run_realtime_generic`
   and `with_dedup_check` are removed without aliases.
3. **Features are recomputed on the sim window in the backtest.** The
   backtest calls the same callback at each event on the window sim reads, so
   the two read equal values from equal bars, whatever the feature's memory.
   A strategy defined this way is about twenty times slower to backtest than
   a pre-featured one; that cost is accepted over a second feature path.
4. **`HistorySource` is a protocol in `librae.integrations`**, implemented by
   the caller. It returns the shape a `BarDataFetcher` returns, a `ts` column
   and OHLCV, with funding and borrow attached through `attach_funding_rate`
   and `attach_borrow_rate`, the functions the live binding uses. It is
   called with the history length because only the source knows how far back
   that many bars reach across its calendar and gaps. A perpetual whose
   history carries no funding is refused by `Backtest` before it runs.
5. The CLI flags are unchanged, so `trade.sh` and its protocol versions are
   unchanged.

## Alternatives considered (not adopted)

- **Precompute the features over the whole history and check the warmup**
  (`validate_feature_warmup` before every run). Faster, but the check is
  sampled and has a tolerance, and a series adjusted to the held contract
  reads future prices when adjusted over the whole sample.
- **Stateful incremental indicators.** Equal only from the same starting
  point; a restarted sim would need the indicator state in its checkpoint,
  which the strategy-instance checkpoint decision excludes.
- **`modes` and a `report` hook on the spec** (the first draft). The modes
  follow from whether `history` is set, and the saved result is read back
  with `load_backtest_output`.
- **A precomputed fast path in `run_strategy`.** It is the second path this
  removes; a strategy that needs one runs `Backtest` directly.

## Consequences

- Each strategy's `run.py` becomes a `StrategySpec`; its backtest data code
  becomes a `HistorySource`. Panel and snapshot examples and research scripts
  keep calling `Backtest` directly with `build_run`.
- Backtests through `run_strategy` change wherever a feature has memory longer
  than `warmup_periods`, and take about twenty times longer.
