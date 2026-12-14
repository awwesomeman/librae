# A backtest reads the bars before its start as warmup

Date: 2026-12-14
Status: Accepted

## Contents

- [Context](#context)
- [Mainstream practice](#mainstream-practice)
- [Decision](#decision)
- [Alternatives considered (not adopted)](#alternatives-considered-not-adopted)
- [Consequences](#consequences)
- [Sources](#sources)

## Context

The same strategy and bars made different first decisions in a backtest and a
sim, and its features could read different windows.

- `Backtest` did not read `config.start`. It decided on the first bar it was
  given, so the caller chose the start, the warmup and the trimming. A sim
  decides only once every symbol has the readiness history, so a backtest's
  first trades had no sim counterpart.
- Sim/live gave a per-symbol `feature_fn` the last
  `max(warmup_periods, adv_lookback_sessions + 1)` bars, while its batch path,
  the backtest batch path and `librae.testing.validate_feature_warmup` used
  `warmup_periods`. Setting an ADV limit changed a sim's features.

## Mainstream practice

LEAN's warm-up: "In backtests, it changes the start date of your algorithm to
an earlier time." "In live trading, it fetches data from before your
deployment and fast forwards through your strategy up to the present day."
"You can't place trades during the warm-up period." [1]

## Decision

1. **Warmup segment.** With `config.start`, the events whose bars start
   before it are warmup: they feed `ctx.market_data`, the batch feature
   window, the roll guard's contract tracking and the previous-bar volume a
   fill reads, and nothing is decided, filled, valued or snapshotted on them.
   A `decide_at` time reached during warmup is skipped.
2. **Readiness.** Trading starts at the first event whose bars start at or
   after `start` once every symbol has `ExecutionPolicy.history_periods` bars,
   counting the event's own: the condition a sim waits for. Once ready, a
   sim decides every symbol's newest bar, so an earlier event made only of
   newest bars starting at or after `start` is decided too; off one bar
   grid, another symbol's newest bar can complete before the event that
   completes the warmup. At readiness both engines decide each symbol's
   latest bar; a symbol with fewer than `history_periods` bars by that bar's
   time is the strategy's to handle, through `ctx.available_symbols` or its
   own checks. A short warmup delays the first decision with a warning; a run that never reaches it raises. `run_metadata.started_at` is
   the first decided event's first bar.
3. **One feature window.** `history_periods` is `warmup_periods`, or
   `adv_lookback_sessions + 1` when longer. Sim/live keeps and waits for that
   history so ADV can be computed, but its feature functions, per symbol or
   batch, get the last `warmup_periods` bars, the window the backtest batch
   path already used.
4. **Without `config.start`**, or without `config`, the run is unchanged:
   every bar given is traded and no readiness is waited for.

## Alternatives considered (not adopted)

- **Raise when the warmup before `start` is short.** A sim with a short feed
  waits rather than fails; waiting keeps a backtest of the same bars in
  agreement with it.
- **Wait for readiness in every configured backtest.** Without `start` there
  is no stated boundary between history and trading, and every run given
  only its trading bars would silently lose its first trades.
- **Leave ADV out of readiness.** Fills are refused while ADV is missing, and
  sim already waits for the ADV history; the backtest mirrors the sim rather
  than the reverse.
- **Read `config.end` too.** The data's last bar already ends the run; trimming
  by `end` is a separate change.

## Consequences

- A backtest with `config.start` changes its first trades and its equity
  curve, which now begins at the first decision. A caller that trims its bars
  to `start` must pass the warmup bars before it instead, or its first
  decision moves `history_periods - 1` bars later.
- A sim or live run with an ADV limit longer than `warmup_periods` gives its
  per-symbol `feature_fn` fewer bars than before.
- Backtest and sim parity is tested by
  `tests/engine/test_backtest_warmup.py`: ADV, `decide_at`, a symbol listed
  later, symbols on different calendars, and a TAIFEX series rolled by the
  engine on D1 and M1 bars.

## Sources

1. QuantConnect, "Warm Up Periods",
   <https://www.quantconnect.com/docs/v2/writing-algorithms/historical-data/warm-up-periods>
   (read 2026-12-14). <!-- date-ok -->
