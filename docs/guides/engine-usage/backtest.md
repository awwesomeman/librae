# Backtest and data inputs

Running `Backtest`, the data contract for its input frames, and analysis of
the trades it produces. Part of the [engine usage guide](../engine-usage.md).

## Contents

- [Backtest](#backtest)
- [Backtest data contract](#backtest-data-contract)
- [Same-symbol multi-frequency inputs](#same-symbol-multi-frequency-inputs)
- [Trade outcome analysis](#trade-outcome-analysis)

## Backtest

```python
from librae import Backtest, Strategy, OrderIntent, Context, RunConfig


# 1. Define a strategy
class MyStrategy(Strategy):
    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        if ctx.positions.get(ctx.symbol):
            if ctx.bar.get("exit_signal"):
                return [OrderIntent(action="close", symbol=ctx.symbol)]
            return []
        if ctx.bar.get("entry_signal"):
            return [OrderIntent(action="long", symbol=ctx.symbol)]
        return []


# 2. Run the engine on a (symbol, datetime) frame from your own data pipeline.
#    `config` is a RunConfig, defined in the next snippet.
bt = Backtest(data=df, strategy=MyStrategy(), config=config)
bt.run()

# 3. Get the result
output = bt.build_output()  # BacktestOutput
```

`Backtest` has two first-class construction styles. `config=RunConfig` (used
here; the CLI builds one through `librae.orchestration.cli.build_run()`)
resolves a cost model per symbol and is the style the database pipeline needs.
Passing `initial_balance`, `currency`, `cost_model` and `instrument_overrides`
directly needs no `RunConfig`, as in the
[README quickstart](../../../README.md#quickstart). With `config`, its
instrument, execution and risk settings are the only source.

A minimal `RunConfig` for a registered symbol (here `BTCUSDT`, spot) names
the strategy, symbols, bar size, market, data source, mode, and account;
every other field has a default:

```python
from librae import AccountConfig, RunConfig

config = RunConfig(
    strategy_name="my_strategy",
    symbols=("BTCUSDT",),
    timeframe="H1",
    market="crypto",
    data_source="binance_spot",
    mode="backtest",
    account=AccountConfig(currency="USDT", initial_cash=100_000.0),
)
```

An unregistered symbol is declared in `instrument_overrides`, and a futures
symbol also needs its costs and rolls; see
[Daily futures bars](instruments-and-futures.md#daily-futures-bars-timestamps-costs-and-rolls). The
other `RunConfig(...)` snippets in this guide show only the field they
discuss; `...` stands for the fields above.

The list of closed trades, one row per trade with its costs and financing,
comes from `closed_trades` (see [performance analysis](../performance-analysis.md)):

```python
import pandas as pd

from librae import closed_trades

trades = closed_trades(
    pd.DataFrame(output.position_events),
    pd.DataFrame(output.financing_cash_flows),
)
```

To go from long to short (or the reverse) in one decision, see
[Reversing a position](order-contracts.md#reversing-a-position). `Backtest` only consumes the
DataFrame it is given: it never reads a database or calls an API.

**Data format**: a MultiIndex DataFrame `(symbol, datetime)` + raw, unshifted
OHLCV + point-in-time feature columns. A strategy observes completed bar T and
the engine owns the execution delay, so an intent is first eligible on T+1.
Callers must not pre-shift prices or signals to model that delay; doing so
delays execution twice. Feature construction remains the caller's
responsibility and must not use information unavailable at T. With
`feature_fn` the frame holds raw bars and the engine computes each bar's
features on the window sim uses
([feature callbacks](../external-data.md#broker-ohlcv-outside-the-engine)).

**Warmup before `start`**: with `config.start` set, the bars that start
before it are warmup, the history a sim fetches before its first decision.
They feed `ctx.market_data`, the batch feature window, and the previous-bar
volume a fill reads, but nothing is decided, filled or valued on them, and
`decide_at` times that read them are skipped. The first decision is on the
first bar at or after `start` once every symbol has
`ExecutionPolicy.history_periods` bars, counting that bar, as sim waits for,
and every later event is traded. A shorter warmup delays it with a warning,
and a run that never gets there raises. Pass `start` and at least that many
bars before it; the result, `run_metadata.started_at` included, begins at
that bar, and with `decide_at` the first decision is at the first decision
time that reads that bar or a later one. A sim launched before readiness also decides, once ready, each
symbol's newest bar; off one bar grid one can complete while another symbol
is short of history, which the strategy handles through
`ctx.available_symbols` or its own checks. Without
`start`, every bar given is traded. `config.end` is not read: the data's last
bar ends the run. A runner built with
[`run_strategy`](../../architecture/run-configuration.md#run_strategy-one-strategy-definition-for-every-mode)
fetches the warmup and the window for it. ([decision](../../decisions/2026-12-14-backtest-warmup-segment.md))

**Execution facts**: `output.execution_facts` counts how much of the result
rests on cost and financing assumptions: the share of traded value priced with
any market-default cost field, and the bars a spot short was held without a
`borrow_rate`. Definitions are on `librae.ExecutionFacts`. `run()` logs them
once, as a warning when any is non-zero; a non-zero fact never fails the run.
They are part of the result but not yet stored in the database; the next
schema revision stores them with the run.

## Backtest data contract

**Unshifted is a timing contract, not a price-adjustment flag.** The engine
cannot infer whether OHLCV is adjusted. Execution-oriented tests should
normally supply historically observable, unadjusted prices. Librae has no
ledger model for splits, dividends/coupons, FX/base currency conversion, cash
yield, or settlement lag, and rolls futures only on a series declared `roll`
(below). Adjusted/continuous
series can be research inputs, but using them as fill prices makes the
cash-and-position simulation economically incomplete.

**A continuous series cannot be held through a contract switch**, unless it
is declared `roll`. A continuous series splices one contract onto the next,
so a position held across the switch would book the price gap between the
two contracts as PnL. A series declared `roll` names each bar's contract on
its product's schedule and the expiring contract's open on each switch bar,
checked before the first bar, and the engine rolls its positions
([Rolling a position on the schedule](instruments-and-futures.md#rolling-a-position-on-the-schedule)).
For any other, where the switch is comes from the data:

- **Bars that name their contract.** A `contract` column, a non-empty string
  on every bar of the symbol (for example `TX202611`), gives the contract each
  bar is priced on, and the switch falls between two bars. A backtest raises
  when a position is still held into the first bar of the next contract, so
  the exit must fill on the old contract's last bar. The column must follow a
  schedule known in advance, such as a calendar roll: the strategy is warned
  from it before the switch (below). This is the rule for any symbol, of any
  venue, whose data names its contracts.
- **A registered TAIFEX alias read from its registered `data_source`**
  without that column (Shioaji's `TXFR1` or `MXFR2` from `shioaji`) falls back
  to the venue's alias rule: the alias moves to the next contract partway
  through the final settlement session, at a time its bars do not show. A
  backtest raises when such a position is still held at the close of any bar
  in that session, when a fill in that session is not at a bar's open (a stop,
  take-profit or limit reached inside the bar may be priced on the next
  contract), or when a position is carried over the session and the session
  has no bar. Only the session's first open still belongs to the old
  contract.

Any other continuous series (`continuous_alias=True`) without a `contract`
column is refused: its roll is unknown, and guessing it would book the gap
between contracts as PnL. The data source is the declared one (the run's or
the symbol's `data_source`, or a direct `Backtest`'s), so declare where the
bars come from. Exact contracts (`contract_month`) are not checked. Sim and
live apply only the alias rule.
When to roll stays a strategy decision: `Context.exit_before_roll` holds the
symbols to close on this bar or an earlier one (with a `contract` column, the
last bar whose close fills on the old contract; under the alias rule, the bars
of the session before the settlement session); re-enter after the switch to
stay exposed. `taifex_final_settlement_day` gives the settlement day of a
TAIFEX contract month.

A daily TAIEX-futures series from a caller's own store needs only its
product and its contracts:

```python
config = RunConfig(
    ...,
    symbols=["TXR1"],
    market="tw_futures",
    data_source="my_store",
    instrument_overrides={
        "TXR1": {"product": "TX", "data_adapter": "my_store", "continuous_alias": True},
    },
)
bars["contract"] = contract_of_each_bar  # e.g. "TX202611", keyed like the bars
```

A direct `Backtest` takes the same declaration through its
`instrument_overrides` keyword and refuses a symbol that is neither registered
nor declared. It books PnL with the cost model it is passed, so that model's
`multiplier` must equal the product's (TX books 200 per point), or the run is
refused:

```python
Backtest(
    data=bars,
    strategy=strategy,
    currency="TWD",
    cost_model=dataclasses.replace(CostModel.zero(), multiplier=200.0),
    data_source="my_store",
    instrument_overrides={"TXR1": {"product": "TX", "continuous_alias": True}},
)
```

The backtest boundary fails fast on malformed input. Index levels must be
exactly `(symbol, datetime)`; `(symbol, datetime)` pairs are unique; timestamps
are timezone-aware and increasing within each symbol; and `config.symbols`, when
provided, exactly matches the symbols in the frame. Required OHLCV values are
numeric, prices are finite and positive, every bar satisfies
`low <= open/close <= high`, and volume is non-negative and finite or missing.
Missing (NaN) volume means the source reports none, as for an index: it is
never read as zero, and whatever needs it (a volume cap, impact, ADV) rejects
the fill instead. Validation never
sorts, forward/backward-fills, clips, or otherwise repairs data because those
operations can change the point-in-time research sample and must remain
explicit ETL decisions. Runtime frames use the same OHLCV value validator before
entering the cache; an invalid refresh is logged and cannot create a new event.

For an `OrderIntent`, `limit_price` is a one-eligible-bar limit order. A
buy fills when the bar's low reaches the limit and a sell fills when its high
does; a gap through receives the opening price. An unreached limit expires
after that bar and is logged. Simulated market orders fill at the next
eligible bar's open, the first price available after the decision. A strategy never embeds a
historical bar field in its decision. `PortfolioWeights` uses the same
next-open policy; use per-symbol `OrderIntent`s for limits.

Historical data may additionally provide non-null boolean `can_buy` and
`can_sell` columns as a required pair. The data adapter must normalize
market-specific price limits, halts, auctions, and empty-book states into these
side-level facts. Entry, ordinary close, stop, margin-call, drawdown, and
terminal fills share the rule. A strategy's one-shot intent on a side the bar
cannot trade expires with a `side_not_tradable` skip, as live reports it.
Triggered adverse stops and queued engine exits
remain pending until the required side is tradable — or, on every
`rebalance_residual_policy` including the default, until a bar's volume or
ADV budget can fill any of it; a bar too thin to fill at all carries the exit
to the next open rather than dropping it. A terminal backtest raises rather
than inventing liquidity. Omitting both columns explicitly means the data
source supplied no side-tradability state. These facts must never be inferred
from the selected execution broker because one broker may route many markets.
Do not create forward-filled OHLCV rows for a closed market. Keep the panel
sparse: the engine retains each open position's last observed close for
valuation without exposing that mark to strategy signals, stops, holding age,
or execution. `can_buy=false` / `can_sell=false` describe a real observed bar
whose relevant side cannot trade (for example a halt or price limit); they do
not mean that the row is valuation-only.
Shioaji's per-contract `limit_up`/`limit_down` fields are used only to validate
an outgoing limit price for that resolved venue contract; they are not a
cross-market backtest rule.

OHLCV cannot determine whether an intrabar high or low happened first. A new
position therefore receives same-bar stop/take-profit processing only when its
entry is known at the bar open (a market order or a limit that gaps through at
open). Protection for a resting limit begins on the
next observed bar. This conservative rule prevents a target reached before the
entry from being recorded as profit without introducing an invented intrabar
path model.
Once protected, a take-profit already crossed at the bar open fills at the
open, since the open is the first observable price; past the open a same-bar
collision resolves conservatively, stop-loss before take-profit (see
`resolve_stop_exit`).

Orders marketable at the open fill first, then queued market exits (a capped
stop's remainder, a margin call's reduction), which belong to the open and read
no trigger price. Limits that reach their price only after the open fill next,
on what the open left of each position and of its liquidity budget; a position
the open closed lends its same-bar protection to none a limit opens. Stops and
targets are checked last. The same limit applies to an existing position: when
a pending decision would fill at a non-open price on a bar where that
position's protection triggers, or where the whole position is still owed a
market exit the open could not fill, the engine will not guess which came
first. It declines to fill on that bar
rather than picking a convention. With `max_rebalance_delay_bars` set, the
whole-book target waits for a later bar and the protection executes alone on
this one at its own price, which resolves the ordering instead of assuming
it; on the zero default the run raises. A residual carried by a deferred
`rebalance_residual_policy` is covered by the same rule on every bar it
slices, which is where the collision is most likely: the residual persists
across bars while a protection can trigger on any of them. Other bar-level engines answer the
same question with a documented heuristic or a configuration flag — see
[the intrabar ambiguity ADR](../../decisions/2026-09-07-intrabar-ambiguity-defers-rather-than-aborts.md)
for why waiting is preferred here.

## Same-symbol multi-frequency inputs

A run has exactly one **executing** cadence per symbol: two primaries for one
position would mean two execution cadences for one book, which the backtest
already refuses. Extra frequencies are therefore **auxiliary** — read-only
context reached through `ctx.market_data.history(subscription)`, never a source
of fills.

```yaml
strategy:
  symbol: BTCUSDT
  timeframe: 1h
  auxiliary_subscriptions:
    - symbol: BTCUSDT
      timeframe: 1d
```

The symbol must already be in the run, so the input reuses its resolved
instrument, calendar and data route rather than introducing one the run never
resolved; a different instrument as context is not this feature. An auxiliary
may not repeat the primary cadence, and it inherits the run's `session_mode` —
declaring a different one would be a claim the wire cannot keep, since the
fetcher is bound once per symbol to the run's mode. Auxiliary inputs are part
of `config_hash`: the strategy sees different data, so it is a different run.

Backtest is handed its auxiliary frames through `auxiliary_data`; live fetches
them. When a `RunConfig` declares auxiliaries, `auxiliary_data` must supply
exactly those identities, so the same config cannot mean different things in
the two modes. Passing frames without declaring them remains supported — that
is the Python-API mixed-frequency path, which never claimed live parity.

Availability still governs visibility: a daily bar opening this morning is not
in the view until it completes, exactly as in backtest replay. Auxiliaries
produce no execution events, so they carry no durable watermark and a restart
simply refetches them; they also cannot hold the readiness gate, which is about
the inputs a run executes on.

Nothing about an auxiliary's health may stop the primary from executing. A
failed fetch, or rows that fail normalization, log and keep the previous frame;
a declared identity stays visible to the strategy with an empty history rather
than disappearing from `ctx.market_data`. A stalled auxiliary feed is alerted
with the same edge-triggered diagnostic as the primary, but never holds the
run. Freshness is judged from the cached frame once per cycle, whatever the
fetch did: checking only after a successful fetch would inspect the feed
exactly when it is healthy enough to answer, so a feed that raises or returns
nothing — the two ordinary ways one dies — would age silently. A subscription
that has never delivered at all is logged rather than alerted, since there is
no observation for it to be late relative to. Refetching is skipped until the calendar says a new observation could
exist, so a daily auxiliary is not pulled once per hourly poll.

## Trade outcome analysis

`librae/core/metrics.py` is the SSOT for reconstructing analytics lifecycles
from canonical `open`/`add`/`reduce`/`close` events. A position lifecycle is
one per-symbol `0 → N → 0` interval; a realized exit is each `reduce` or
`close`. These are deliberately different populations. Incomplete
end-of-sample lifecycles are reported but excluded from completed-lifecycle
summaries.

Trade analytics require `Mapping[str, pd.DataFrame]`, with one sorted, unique,
timezone-aware OHLCV frame per event symbol. `open` is required along with
`high`, `low` and `close`, and a frame without it raises `ValueError`. Pass the
bars the run traded on, or those it stored (`load_run_bars`): a fill counts as a
market order at the open only when its price equals its bar's `open`, so on
rounded or back-adjusted bars the entry bar's range silently drops out. Fills
outside their bar's range prove such a mismatch and are logged as a warning;
small roundings are not caught. A fill whose own bar is missing is placed in the
bar before it. Horizons advance by subsequent
observed bars of that symbol, never by a portfolio-wide row shift. A frame
that names each bar's `contract` ends an anchor's horizons at its contract's
last bar, as `compute_signal_outcomes` does: past it, the gap between two
contracts would count as a return. The public
fact/summary split is:

| Analysis | Facts | Summary weight |
|---|---|---|
| Actual lifecycle excursion | `compute_trade_lifecycle_outcomes` | equal completed lifecycles, pooled and per symbol |
| Hypothetical post-entry envelope | `compute_trade_entry_outcomes` | equal `open`/`add` anchors at each valid horizon, pooled and per symbol |

`split_lifecycle_by_oos_start(completed, entry_outcomes, oos_start)` splits
already-reconstructed lifecycle/entry-outcome tables by `closed_at`/`anchor_ts`
into in-sample/out-of-sample — split the computed tables, not `position_events`,
so a lifecycle straddling the cutoff is not misclassified as incomplete.
Charting or reporting on any of these DataFrames is caller-owned; see
`examples/trade_report.py` for the compute → tabular-report pattern.

MFE/MAE are gross, direction-adjusted percentage-point price excursions;
costs and notional-weighted portfolio risk remain separate metrics. Adds
change the weighted-average basis prospectively, while reductions preserve
it. They cover every price known to fall while the position was held: the fills,
the full high/low range of the bars between them and of a bar an event fills at
the open of, as a market order does, the close of a bar filled inside, and the
open of the bar the next event falls in. The rest of an event's bar is left out
because OHLCV cannot establish whether its extrema came before or after the
fill, so exact intrabar excursion requires finer-grained data. On a rolled series
they end at the last bar of the contract held: an exit on the switch bar trades the
expiring contract, and that bar's prices are the next one's. The post-entry
envelope counts its horizons from the bar after the anchor's either way.
