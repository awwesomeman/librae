# Engine usage and runtime behavior

Concrete usage examples and runtime semantics for the backtest and live
engines: how to call `Backtest`/`LiveTrader`, and the exact behavior of
execution policy, risk controls, funding, reconciliation, staleness
detection, and monitoring. For system boundaries, layering, and the DB
schema, see `architecture.md`.

## Contents

- [Backtest](#backtest)
- [Backtest data contract](#backtest-data-contract)
- [Declaring an instrument](#declaring-an-instrument)
- [Daily futures bars: timestamps, costs and rolls](#daily-futures-bars-timestamps-costs-and-rolls)
- [Account and multi-asset / stock-picking strategies](#account-and-multi-asset--stock-picking-strategies)
- [Static candidate universe and point-in-time selection](#static-candidate-universe-and-point-in-time-selection)
- [Reversing a position](#reversing-a-position)
- [Related multi-leg order contract](#related-multi-leg-order-contract)
- [Trade outcome analysis](#trade-outcome-analysis)
- [Execution policy, risk controls, and portfolio diagnostics](#execution-policy-risk-controls-and-portfolio-diagnostics)
- [Position financing cash flows](#position-financing-cash-flows)
- [Account margin](#account-margin)
- [Reconciliation (live only)](#reconciliation-live-only)
- [Data readiness and staleness (live and sim)](#data-readiness-and-staleness-live-and-sim)
- [Same-symbol multi-frequency inputs](#same-symbol-multi-frequency-inputs)
- [OHLCV audit delivery](#ohlcv-audit-delivery)
- [Sim monitoring](#sim-monitoring)
- [Mode comparison](#mode-comparison)
- [Use-case capability matrix](#use-case-capability-matrix)
- [Intentional defaults and resiliency fallbacks](#intentional-defaults-and-resiliency-fallbacks)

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
[README quickstart](../../README.md#quickstart). With `config`, its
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
[Daily futures bars](#daily-futures-bars-timestamps-costs-and-rolls). The
other `RunConfig(..., )` snippets in this guide show only the field they
discuss; `...` stands for the fields above.

The list of closed trades, one row per trade with its costs and financing,
comes from `closed_trades` (see [performance analysis](performance-analysis.md)):

```python
import pandas as pd

from librae import closed_trades

trades = closed_trades(
    pd.DataFrame(output.position_events),
    pd.DataFrame(output.financing_cash_flows),
)
```

To go from long to short (or the reverse) in one decision, see
[Reversing a position](#reversing-a-position). `Backtest` only consumes the
DataFrame it is given: it never reads a database or calls an API.

**Data format**: a MultiIndex DataFrame `(symbol, datetime)` + raw, unshifted
OHLCV + point-in-time feature columns. A strategy observes completed bar T and
the engine owns the execution delay, so an intent is first eligible on T+1.
Callers must not pre-shift prices or signals to model that delay; doing so
delays execution twice. Feature construction remains the caller's
responsibility and must not use information unavailable at T.

## Backtest data contract

**Unshifted is a timing contract, not a price-adjustment flag.** The engine
cannot infer whether OHLCV is adjusted. Execution-oriented tests should
normally supply historically observable, unadjusted prices. Librae currently
has no ledger model for splits, dividends/coupons, futures rolls, FX/base
currency conversion, cash yield, or settlement lag. Adjusted/continuous
series can be research inputs, but using them as fill prices makes the
cash-and-position simulation economically incomplete.

**A continuous series cannot be held through a contract switch.** A
continuous series splices one contract onto the next, and a backtest has no
roll ledger, so a position held across the switch would book the price gap
between the two contracts as PnL. Where the switch is comes from the data:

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
terminal fills share the rule. Triggered adverse stops and queued engine exits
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
[the intrabar ambiguity ADR](../decisions/2026-09-07-intrabar-ambiguity-defers-rather-than-aborts.md)
for why waiting is preferred here.

## Declaring an instrument

A symbol already in `librae/config/symbols.py`'s registry needs no
configuration — copy an existing entry for the same broker/asset class as a
working example. An unregistered contract of a built-in futures product
(`ProductInfo` in `librae/config/symbols.py`) sets `product` in its
`instrument_overrides` and inherits the product's specs and fee, leaving only
its route (`data_source`, `data_adapter`, `continuous_alias` or
`contract_month`). Any other unregistered symbol needs `instrument_overrides`
in `config.yaml`, resolved from three separate sources:

1. **The field schema** — routing and identity fields such as
   `venue_symbol`/`currency`/`security_type`/`exchange`/`continuous_alias`/
   `contract_month`, plus the optional common execution rules
   `quantity_step`/`min_quantity`/`price_increment`/`min_notional`. Unknown
   keys and invalid values are rejected when `RunConfig` is built. Accounting
   fields such as `multiplier` and cost-model `tick_size` belong in
   `symbol_cost_overrides`; a contract with no product declares its venue's
   margin terms in `margin` (see
   [Account margin](#account-margin)). Instrument
   metadata is defined by `SymbolInfo`; the
   broker request boundary is
   `PositionRequest`/`OrderRequest` in
   [`librae/live/executor.py`](../../librae/live/executor.py), and both are walked
   through with worked IBKR stock and futures examples in the "Per-symbol
   overrides" section of [`architecture.md`](../../architecture.md).
2. **Broker-specific rules** — which fields a given broker actually needs
   (for example, IBKR SMART-routes stocks by symbol alone and needs
   `exchange` only for futures) are documented in that adapter's module
   docstring: `librae/brokers/{shioaji,crypto,ibkr}_adapter.py`.
3. **The real-world value** (which `exchange` code, which `security_type`) —
   this is the broker's own contract data, not something Librae can look up
   for you. Check the broker's contract search (IBKR TWS/Gateway, Shioaji's
   `api.Contracts`, or `exchange.load_markets()` for a CCXT venue).

A registered symbol can still override select routing fields per run via
`instrument_overrides`; execution broker selection never falls back from
`data_source` — set `strategy.broker` or
`instrument_overrides.<symbol>.broker` explicitly.

Set `quantity_step`, `min_quantity`, and `min_notional` only when they are stable
constraints shared by research and live execution. The engine rounds quantity
down before margin, liquidity, and risk checks, then applies the minimum notional
to exposure-increasing orders; exits are never blocked by an entry minimum.
Set `price_increment` from authoritative venue metadata when strategies submit
explicit limit or protective prices. It is deliberately separate from the
cost-model `tick_size`, which is only a slippage approximation and never an
executable-price authority. Broker-discovered precision and changing venue
rules remain final adapter checks; do not copy a transient value into the
built-in registry.

## Daily futures bars: timestamps, costs and rolls

A daily TAIEX-futures backtest from your own store needs three things beyond
OHLCV: bars stamped where the engine expects them, a cost model with the
contract's economics, and a roll rule. The `XTAIFEX` calendar needs the
`calendars` extra.

### Stamp each D1 bar at its period start

A D1 bar's `datetime` is the instant its period opens, and that depends on
`session_mode`, which the run must declare (`RunConfig.session_mode`, or
`Backtest(session_mode=...)` without a config):

| `session_mode` | A D1 bar holds | Stamp on `XTAIFEX` (Taipei time) |
|---|---|---|
| `extended` (default) | the previous night plus the day session | the night open, 15:00 |
| `regular` | the day session | the day open, 08:45 |
| `overnight` | the night session alone | the night open, 15:00 |

Choose the mode the vendor cut its daily bars for. A stamp that belongs to
another mode is refused, naming the first offending timestamp and the stamp
expected; a date-only stamp (midnight) falls outside every session and is
refused as such. `period_start` returns the stamp for any instant inside the
trading day, such as 09:00 Taipei time. Only trading days have a stamp; a
vendor row for a closed day raises.

```python
import pandas as pd

from librae import period_start

def stamp(day: pd.Timestamp, session_mode: str = "extended") -> pd.Timestamp:
    inside = pd.Timestamp(f"{day:%Y-%m-%d} 09:00", tz="Asia/Taipei")
    return period_start(inside, "D1", "XTAIFEX", session_mode=session_mode)

days = pd.bdate_range("2026-03-02", periods=6)  # one row per trading day
close = pd.Series([20100.0, 20150.0, 20050.0, 20200.0, 20300.0, 20250.0], index=days)
open_ = close.shift(1, fill_value=20000.0)
vendor = pd.DataFrame(
    {
        "open": open_,
        "high": pd.concat([open_, close], axis=1).max(axis=1) + 50,
        "low": pd.concat([open_, close], axis=1).min(axis=1) - 50,
        "close": close,
        "volume": 900.0,
    }
)
vendor.index = pd.DatetimeIndex([stamp(day) for day in vendor.index], name="datetime")
```

To build the bars from 1-minute OHLCV instead, `resample_session_ohlcv(minutes,
86400, "XTAIFEX")` in `librae.core.trading_calendar` cuts `extended` D1 bars
at the night open. It is not re-exported from `librae` and takes no
`session_mode`; for another mode, build the daily bars yourself and stamp
them with `period_start`.

### Cost model

Futures costs are per contract: the multiplier turns index points into
currency, the broker fee is a fixed amount per contract and side, and tax is a
rate on notional. Margin is not a cost: the instrument sets it (see
[Account margin](#account-margin)).

```python
from librae import CostModel

cost_model = CostModel(
    multiplier=200.0,  # TX: currency per index point
    commission_rate=0.0,
    min_commission=0.0,
    commission_per_contract=40.0,  # your broker's fee per contract and side
    slippage_ticks=1.0,
    tick_size=1.0,
    tax_rate=0.00002,  # per side, on notional
)
```

The figures are examples: use your broker's fee. With a `RunConfig`, the symbol's product (`TX`, `MTX`, `TMF`) and
market (`tw_futures`) already supply these fields, and
`symbol_cost_overrides={"TXR1": {"commission_per_contract": 30.0}}` replaces
one of them. A direct `Backtest` takes the model you pass, whose `multiplier`
must equal the product's.

### Which roll rule applies

A continuous series cannot be held through a contract switch (the rule and
its checks are under [Backtest data contract](#backtest-data-contract)). A
direct `Backtest` and a `RunConfig` choose the rule the same way:

| Your series | Declare | Roll rule |
|---|---|---|
| A registered alias read from its own source, such as Shioaji's `TXFR1` | nothing | the venue's alias rule, or the `contract` column when the bars carry one |
| Your own continuous series of a known product, such as `TXR1` | `{"product": "TX", "continuous_alias": True}` in `instrument_overrides` | a `contract` column on every bar; without it the run is refused |
| One exact contract | `{"product": "TX", "contract_month": "202611"}` | no switch, but an end: exit so the order fills by the contract's last bar |

A dated contract (one with a `contract_month`) still held once it has
stopped trading has no bar to close on and is never settled. It has stopped
once its listed last trade has passed, where librae knows it (TAIFEX index
futures: 13:30 Taipei time on `taifex_final_settlement_day`, a quarter hour
before the other months close), or else once a
whole period of its calendar has passed after its last bar without another:
the next session, or for a bar of several sessions, such as `W1`, the next
such period. Without either, nothing is assumed and neither runtime acts.

A backtest raises at the first bar after that, naming the contract. A
simulation halts (`Contract Bars Ended`) only when it is certain: for a
contract with a listed last trade, as soon as its final bar, the one that
trade ends, has been processed with the position still held, or once that
bar has not arrived by its availability plus the publication grace. In the
second case the halt keeps that contract's pending `close` intents (not a
`PortfolioWeights` target), and the bar is processed whenever it comes, with
no later bar to wait for, so a kept close fills on it, exempt from the
exposure limits as it only reduces. A contract judged by its calendar alone
may only be late, so a simulation alerts once (`Contract Bars Overdue`) and
trades on. The
[operational runbook](operational-runbook.md#expired-contracts-in-a-simulation)
has the recovery.

A direct `Backtest` for the second row, using the stamped `vendor` bars and
the `cost_model` above, with one contract name per bar:

```python
from librae import Backtest, Context, OrderIntent, Strategy

class HoldUntilRoll(Strategy):
    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        held = bool(ctx.positions.get("TXR1"))
        if held and "TXR1" in ctx.exit_before_roll:
            return [OrderIntent(action="close", symbol="TXR1")]
        if not held:
            return [OrderIntent(action="long", symbol="TXR1", quantity=1.0)]
        return []

bars = vendor.assign(contract="TX202603")  # the contract each bar is priced on
bars.index = pd.MultiIndex.from_product(
    [["TXR1"], bars.index], names=["symbol", "datetime"]
)
bt = Backtest(
    data=bars,
    strategy=HoldUntilRoll(),
    currency="TWD",
    initial_balance=2_000_000.0,
    cost_model=cost_model,
    data_source="my_store",
    session_mode="extended",
    instrument_overrides={"TXR1": {"product": "TX", "continuous_alias": True}},
)
bt.run()
```

## Account and multi-asset / stock-picking strategies

Each run owns exactly one named account, which is the cash and PnL SSOT for
every configured symbol. The account has one currency and one
cash/equity/risk ledger. `RunConfig.account` and `BacktestOutput.account` are
scalar values; `account_id` remains a stable persistence and reporting key.

Strategies normally use `ctx.cash` and `ctx.equity`; `ctx.account` and
`ctx.account_id` expose the same ledger when its currency or explicit id is
useful. `ctx.cash` is the wallet balance, not what an entry may still use:
that is `ctx.account.available_margin` (see [Account margin](#account-margin)). A deployment with separate broker accounts or currencies runs one
Librae engine per account and coordinates them outside the engine. Librae does
not provide FX conversion, transfer, borrowing, settlement, cross-account
netting, or atomic execution across runs.

Process lifecycle, restart policy and resource isolation belong to an external
process manager (Docker, systemd, Kubernetes); the engine holds a durable
account lease before any broker reconciliation or order work, so separate
launch paths cannot concurrently control the same declared `account_id`.
Readiness is published only after restored state, durable ownership, and
startup broker reconciliation have completed.

These identities have deliberately separate meanings:

| Identity | Meaning |
|---|---|
| `config_hash` | Resolved engine configuration; excludes orchestration and source revision |
| `runtime_revision` | Caller-owned code/image identity accepted by one live checkpoint |
| Image digest or image ID | Deployment artifact identity; the reference Docker flow passes the selected image ID as `runtime_revision` |
| `deployment_id` | Stable external process slot across restarts and revisions |
| `run_id` | Engine run identity restored from the accepted checkpoint |

The repository's deployment acceptance path remains outside the engine. It
publishes the real combined-source image through `build_push.sh` to a
disposable OCI registry, transfers the documented infrastructure subset
through `cloud_deploy.sh` to a clean disposable SSH host, and starts a
digest-pinned broker-free process with `trade.sh`. This certifies packaging,
transfer, Compose, schema, service-network, and process-lifecycle wiring. It
does not certify registry authentication, cloud security policy, broker
credentials, market data, or order execution.

Within an account the engine is portfolio-level. `on_bar()` can return
`OrderIntent`s for multiple symbols. `OrderIntent.quantity=None` spends the
account's available margin (`ctx.account.available_margin`, see
[Account margin](#account-margin)), so multi-symbol decisions should normally
use explicit quantities.

For allocation strategies, return one `PortfolioWeights` instead:

```python
from librae import PortfolioWeights

return PortfolioWeights(
    weights={"AAA": 0.50, "BBB": 0.45},
    reason="monthly allocation",
)
```

The strategy timestamps the target implicitly by returning it for `ctx.ts`
(bar T). The engine resolves it on T+1 using each symbol's actual fill price and
portfolio equity at those same execution prices. The run's `ExecutionPolicy`
selects the simulated fill field; allocation intent does not override execution
semantics.
If an execution bar has a required order side marked untradable,
`max_rebalance_delay_bars` may defer the entire rebalance until every required
side is tradable on one event. No leg fills early. The zero default fails on
the first unavailable execution event; a positive value is a strict upper
bound. Backtests also raise when the sample ends while deferred. Live targets
persist the delay count and wait for a coherent new completed-bar snapshot;
broker-resting time is bounded separately by `live_order_timeout_seconds`.
By default (`"discard"`), a liquidity-constrained fill's unfilled residual is
dropped after its bar.
Set `rebalance_residual_policy="defer_all"` or `"defer_symbols"` to retain
unfilled portfolio quantities across bars. The former waits when any residual
symbol is unavailable; the latter lets independently tradable symbols progress.
Both modes require a positive delay bound and are backtest-only.
Positive weights are long, negative weights are short, and a held symbol
omitted from `weights` targets zero. Reductions and closes execute first in
symbol order, then additions use only the margin actually released. If their
initial margin and costs exceed available margin, all
addition quantities receive one common scale factor so symbol ordering does not
starve later assets.

`PortfolioWeights` uses the run's single account as its capital base. A
cross-account hedge or arbitrage strategy must coordinate explicitly sized
orders across separate runs; hedge ratios remain strategy-owned. Why one run
executes through one venue:
[the one-execution-venue ADR](../decisions/2026-09-09-one-run-owns-one-execution-venue.md).

A symbol is managed by one attribution model at a time. A net position
carries the `group_id` that opened it through every add, close, trade, and
financing record, so it can only be scaled by an intent of that same
identity — grouped-to-ungrouped and ungrouped-to-grouped included. A
`PortfolioWeights` target is ungrouped by nature: it may reduce or flip a
position a group opened (those carry the group's identity out with them),
but a target that would *add* to one raises `ValueError` at planning time,
before any reduction in the same target executes. Close the group first, or
keep that symbol under grouped intents. The check runs on the intents a
strategy returns, never on a confirmed broker fill — a fill is settled
state and is always booked; see the
[group identity ADR](../decisions/2026-09-07-group-identity-enforced-at-plan-time.md).

Weights need not sum to one; any remainder stays in cash. When
`Backtest(..., record_position_snapshots=True)` is enabled,
`BacktestOutput.position_snapshots` contains quantity, signed market value, and
signed realized weight (`market_value / equity`) for every open position on
every event. `BacktestOutput.allocation_snapshots` adds target weight, achieved
weight, and drift for every configured symbol. Both are opt-in because
retaining O(events × configured symbols) facts can be expensive for a large
universe.

## Static candidate universe and point-in-time selection

Backtest, sim, and live runs use a predeclared candidate universe. For stock
selection, configure a survivorship-bias-free candidate superset and provide
point-in-time membership or eligibility as input data. The strategy filters
the currently eligible observations before ranking or optimization and returns
a complete `PortfolioWeights`; an omitted holding is therefore targeted to
zero.

`ctx.symbols` is the configured universe. `ctx.available_symbols` and
`ctx.bars` contain only symbols with a real current bar, so a temporary missing
observation does not become a universe change. A last-known close is a
valuation mark only and cannot trigger execution, stops, signals, or
holding-age increments.

Runtime discovery of an undeclared instrument is not supported: Librae does
not add or remove symbols, create or cancel market-data subscriptions, or
warm up a newly discovered symbol while a process is running. Those lifecycle
operations require reconfiguration and restart; they are not behavior that
strategy code should emulate.

Per-symbol `OrderIntent`s become eligible on that symbol's next observed bar
(in a backtest or sim, the first that starts once the decision's bars were all
available) and can wait indefinitely without blocking anything else. `PortfolioWeights`
is intentionally synchronous and must be immediately executable when
returned: the strategy checks `ctx.available_symbols` for every non-zero
target and currently held symbol *before* returning one — the engine does not
wait across periods for a grouped decision's data to arrive, and rejects one
that is missing a required bar rather than queueing it. Use per-symbol order
intents for asynchronous cross-market execution.

## Reversing a position

A long becomes a short (or the reverse) in one decision with either type:

```python
# Order intents: close the whole position, then enter the other side.
return [
    OrderIntent(action="close", symbol="AAA"),
    OrderIntent(action="short", symbol="AAA", quantity=10.0),
]

# Weights: a target on the other side of the held position.
return PortfolioWeights(weights={"AAA": -0.5})
```

Both reduce, then add. A backtest or sim fills the close and the entry at the
same fill point; live sends the entry only after the close has filled.

- A decision holds one intent per symbol. The one exception is the pair above,
  in that order: a `close` with no quantity (or at least the held quantity),
  then a `long` or `short` opposite the held position, both ungrouped market
  orders whose `time_in_force` is not `day` or `gtc`. Anything else raises
  `ValueError` on the emitting bar.
- An entry that finds the close incomplete (volume-capped, below the venue
  minimum) is refused, so the position ends smaller, never larger, than asked.
  A rejected or partly filled entry leaves the position flat or partial.
- Live never sends an entry to open a position while the ledger still holds
  the symbol. A close that ends any way but filled (rejected, cancelled,
  expired, timed out, partly filled), for a grouped position too, halts the
  account and drops the entry; so does any halt before the entry is sent. A
  failed entry halts as any failed ungrouped order does.
- An entry refused because the opposite position is still open, whether no
  close came before it or that close did not complete, is a `decision_skipped`
  event (reason `opposite_side`) and is logged once per symbol per run.

## Related multi-leg order contract

This section is the canonical `group_id` execution contract. Summaries in API,
architecture, and operational surfaces must preserve the mode boundary below;
`group_id` never upgrades serial broker requests into venue atomicity.

`OrderIntent.group_id` ties explicitly sized, related orders together for
synchronous research simulation. It covers spreads, rolls, inventory hedges,
and ordered cross-instrument exposure transitions without encoding
strategy-specific arbitrage types. Any number of independent groups — and
ungrouped intents (`group_id=None`) — can coexist in one decision, so multiple
concurrent arbitrage strategies each express their own group without blocking
each other or the rest of the decision.

Atomic multi-leg execution means the venue accepts the group as one
all-or-none transaction: every leg fills or none does. Separate API requests,
whether serial or concurrent, do not provide that guarantee; compensating
orders can add further exposure instead of restoring a portfolio. No adapter
currently exposes a venue-native combo order, so live execution submits each
leg of a group serially. If any leg in a group is rejected, cancelled, or
times out, the engine cancels that group's remaining legs and alerts —
unrelated groups and independent intents keep executing; it does not attempt
to unwind legs that already filled. Its unsent legs leave the queue in the
write that records the failed leg, so a restart never finds them queued
without it. A `PortfolioWeights` rebalance whose
grouped leg fails that way stops whole without halting, because replanning
it would send the same leg again. The strategy's decision on the next bar
replans from the current book: on the bar the failed leg was planned on the
strategy is not evaluated, so a leg goes out at most once per bar. A leg the
order poll sent ahead of any bar, such as one a failed write left queued,
went out on the next bar processed, which is held instead. The stop
holds in the process before it is written: its alert goes out, saying
`not recorded yet (<error>)` if the state store fails the write, and the
error then fails the cycle; the poll's retry of the bar neither replans nor
asks the strategy. The stop and its bar are checkpointed, so only a restart
before the store records them may send the leg once more.
If that symbol's leg ends unfilled again on the next target rebalance, with
no fill of the symbol between, the account halts instead, with the order's
alert saying the leg failed on the previous target rebalance too: a refusal
that repeats with nothing changed has a cause the engine cannot fix, and
replanning would send the leg on every bar. A fill of the symbol, a target
rebalance that completes, or a halt starts it over.
If a broker adds native combo support in
the future, use that adapter-specific capability instead. Before anything is
submitted, live planning preflights each group as a whole: a grouped `close`
for a symbol with no open position, or a grouped leg with no reference
price, fails its group and nothing in it is sent. The ungrouped form of
either is skipped as a no-op, exactly as in simulation — a close may
legitimately arrive after its position is already gone (an idempotent
close, or restart drift), and that must not halt the account.

Whether to close an already-filled leg after its sibling failed is a
strategy risk decision, not something the engine can decide generically —
the correct response depends on the strategy's hedge substitutability and
risk tolerance, which the engine has no visibility into. The engine does not
halt the account for a scoped group failure, so `on_bar` keeps being called
on the next completed bar as usual; the strategy sees the imbalance directly
through `ctx.positions` (the same information it used to assign `group_id`
in the first place) and can close the naked leg with an ordinary
`OrderIntent(action="close", ...)` through the normal decision path — no
separate recovery API is needed or provided.

```python
from librae import OrderIntent

return [
    OrderIntent(action="long", symbol="BTCUSDT", quantity=0.10, group_id="basis"),
    OrderIntent(action="short", symbol="BTCUSDT-PERP", quantity=0.10, group_id="basis"),
]
```

Every entry intent sharing a group_id requires an explicit quantity, and a
symbol cannot appear twice in one decision (grouped or not). A `close` leg
may omit its quantity to mean the whole position — the one way to exit a
leg whose size changed underneath the strategy, for example after a
volume-capped stop reduced it. The strategy checks `ctx.available_symbols`
for every member of a group *before* returning it — one event must already
contain every member, or the engine rejects the decision rather than
waiting across periods for it. Backtest/sim then executes a synchronous
OHLCV approximation. This is useful for strategy research but does not
claim intrabar sequencing, venue atomicity, or guaranteed recovery in
production.

A group is the strategy's request for fill-or-kill, so backtest/sim proves
every leg can fill *as written* before any intent in the decision executes,
and raises `ValueError` if one cannot: a leg with no executable price, a
`close` for a symbol with no open position, or a `close` whose quantity
exceeds the position. These are decision-time errors the strategy can see
and fix on the first bar, so they fail loudly rather than as a skip event.
Once past that gate, a group that the venue only partly fills — margin, bar
volume, or ADV budget — is rolled back with no mutation and recorded as a
`group_unfillable` runtime event with its `failed_reasons`; the ungrouped
intents and other groups in the same decision still execute. While the
account is in margin call, a group's entry legs are refused and each of its
`close` legs fills on its own, as far as its bar allows
([Account margin](#account-margin)). See
[the grouped-decisions ADR](../decisions/2026-08-05-grouped-decisions-no-engine-side-waiting.md)
and [its follow-up on close legs](../decisions/2026-09-07-grouped-close-legs-and-loud-preflight.md).

A position carries the group that opened it through every add, close, trade,
and financing record, so it can only be scaled by an intent of that same
identity. That is checked when the order is planned, over the whole batch and
before the first intent executes, so a violation anywhere leaves the book
untouched — in live too, since live order planning replays the same simulated
execution. A fill the broker has already confirmed is always booked: a
mismatch there is a reconciliation concern, not grounds to refuse an
execution the venue has made. See
[the group identity ADR](../decisions/2026-09-07-group-identity-enforced-at-plan-time.md)
and, for how this constrains `PortfolioWeights`, the account section above.

Examples include TAIFEX near/next-future/cash-proxy and Binance
spot/perpetual/delivery-future spreads. Every member of one group belongs
to the run's single account. Cross-account or cross-currency execution requires
separate runs and a strategy-owned coordinator with an explicit FX/valuation
model.

Continuous near/next/quarterly aliases are dynamic identities, not exact
contracts. They are orderable only when the selected adapter implements that
explicit route (for example Shioaji's native `TXFR1` or IBKR front-month
resolution); the repository's Crypto orchestration rejects its research-only
continuous series.
A strategy that needs expiry-stable exposure supplies `contract_month` and a
unique canonical `symbol`. Roll timing remains an upstream strategy decision;
the engine never silently converts an exact contract into a rolling alias.

Execution then deliberately diverges:

- **Backtest/sim:** an OrderIntent decided at T is eligible on that symbol's
  first observed raw bar that starts at or after T, the latest availability
  its event had seen. Bar fields, one-bar numeric limits, stops, take-profit,
  margin calls, and estimated costs belong to this deterministic simulation
  model.
- **Live:** each batch of newly completed bars is an event and its ready intent
  is submitted immediately. A delayed symbol may create a second event with
  the same timestamp. Current prices may size requests but local execution
  facts come only from broker reports.

Quantity feasibility does not diverge. `SymbolInfo.quantity_step` and
`min_quantity`, when configured, round explicit and target-derived quantities
toward zero before margin, volume, and risk checks in both modes. A
reduction, a target's included, stops short of a remainder below the minimum,
which no order could close, and leaves the smallest executable quantity instead,
reporting the difference as `quantity_not_executable`; a position already
below it (one opened elsewhere) is skipped as
`quantity_not_executable`, as a venue refuses it. Grouped legs
must preserve their relative scale after rounding. Live adapters remain the
final authority for current venue-specific precision and minimums, and their
prepared result is checked again before submission. Short feasibility does not
diverge either: a short intent or negative weight on spot without short-sale
margin terms, such as crypto spot, fails decision preflight on the emitting bar
in every mode (`SymbolInfo.can_short`).

OHLCV caches are sorted and deduplicated. Of two versions of a bar the later
`available_at` wins, and under the same one the fetch that changed its values,
since a source can revise a closed bar in place; a new version of a bar
already decided is recorded beside the old one (`run_bars` in
[architecture.md](../../architecture.md)). Mode-specific backlog handling is
defined under data staleness below. Both modes advance a durable per-symbol
watermark only after successful processing. A late symbol at the same
timestamp is processed with any same-timestamp bars already present in cache,
so a waiting target basket can become executable; in sim that decision
replaces what the earlier one on those bars left pending, since a backtest
decides them once. A bar delivered after a
later-starting event was decided is decided at its own start, without the
bars decided there, or off one bar grid at its own availability; how events
are ordered and held is in
[architecture.md](../../architecture.md#data-acquisition-and-ownership-boundary).
If a backtest still holds a symbol
without a real bar in the final
event, forced liquidation fails explicitly rather than fabricating a fill
from its last mark; off one bar grid each position closes on its own last bar.

This is a **data-driven event clock**, not a calendar-driven event generator.
Input timestamps must be timezone-aware and every adapter/ETL path must use
the same convention: `ts` is the UTC bar-start instant. A bar becomes eligible
only after its interval close; fixed-duration bars use `ts + timeframe`, while
calendar-aligned bars use the actual segment/session close. Adapters drop a
final still-forming interval, and hold back a newest bar whose close has
passed until the source shows it closed: a later bar appears, one more period
ends, or, for a bar that ends its trading segment, a short settle passes.
Sources keep filling a bar after its close and a decision taken on a short bar
cannot be redone; the rule and its evidence are in
`librae.brokers.base.drop_incomplete_ohlcv`. A poll as long as the bar can
then leave decisions a bar late. A Shioaji date window
returns whole bars only:
intraday bars that start on its dates and daily bars of its trading days, with
the minutes fetched as far either side as those bars reach. Keeping the
vendor's bar start avoids shifting shortened or session-ending bars to an
invented duration. A Shioaji poll without dates is served from the tick
subscription, seeded by `kbars()` from yesterday or, when the trading calendar
says fewer bars than asked for closed since, from as far back as it says they
reach, within the 30 days one `kbars()` query spans; a longer warmup or replay
needs a `warmup_fetcher`. It is verified for futures only; a stock, index or option
symbol needs a date window, and a poll of one raises `ValueError` before any
query, because `kbars()` is capped at 270 queries a session and cannot be
polled. A live or sim run polls without dates, so `LiveTrader` refuses at
construction, before any fetch, a Shioaji-routed symbol that is not a future:
a declared `security_type` other than `FUT`, or none on a `spot` instrument.

`SymbolInfo.calendar_id` is the SSOT for mapping an observed timestamp to its
trading-session label. The built-ins use `24/7`, `XNYS`, and `XTAIFEX`;
unregistered instruments set `instrument_overrides[symbol]["calendar_id"]`.
Standard IDs are resolved by `exchange_calendars`. `XTAIFEX` (15:00 night
open) and `XTAIFEX_1725` (17:25 night open) are Librae extensions that label a
Taiwan-futures night session with its following regular-session date.
`SIFMA_US` is a Librae extension for daily US bond and credit series: its
sessions are the days SIFMA did not recommend a full close of the bond market,
an early-close day included; its first session is 1997-01-02<!-- date-ok -->. Its daily bars
are stamped at the 07:00 ET session open; those hours come from
pandas_market_calendars and are unverified, as SIFMA publishes none.
`sessions_in_range(start, end, calendar_id)` lists any calendar's sessions
between two dates.
Shioaji's clock correction remains adapter-specific and is not a calendar:
`librae.brokers.shioaji_time.shioaji_kbar_starts` turns its raw kbar stamp, a
Taipei wall clock posing as UTC that marks the minute's end, into the UTC
minute start. Some TAIFEX futures' kbars give the trades matched at a
segment's closing instant a minute of their own, stamped one past the close;
on the TAIFEX calendars `librae.brokers.shioaji_time.fold_closing_minutes`
merges that minute into the segment's last one, so those trades count toward
the session they closed. The adapter applies it; a caller that reads kbars
itself applies it to the start-stamped minutes before stamping `available_at`.
Stock and index kbars are not covered: whether theirs do the same is
unverified.

Session bars follow the venue's attribution rule. Intraday buckets count from
each segment's open (`XTAIFEX`: 15:00 night, 08:45 day), so a bucket the
segment cannot fill stays as that segment's last, shorter bar. D1, W1 and MN
bars are cut by trading-day label and hold the segments their `session_mode`
reads (below): an `extended` TAIFEX D1 bar is the previous night plus the day
session, stamped at the night open; a `regular` one is the day segment,
stamped at the day open; an `overnight` one is the night alone, stamped at
the night open and closing at the night close. Each is labelled with the
day-session date, and a session with no night (before TAIFEX opened one,
after a traded Saturday, or on an evening TAIFEX cancelled it) has no `overnight` bar. The basis is TAIFEX's
[after-hours trading Q&A](https://www.taifex.com.tw/file/taifex/CHINESE/4/AHTradeQA_ch.pdf)
(2025-06-23 edition<!-- date-ok -->): Q3 assigns night-session trades to the next regular
session, and Q11 publishes each session's prices separately. TradingView's
`TAIFEX:TXF1!` builds the same 60-minute bars, stamped at their start
(observed for 2026-11-02<!-- date-ok -->: the 08:45 bar was O/H/L/C
45000/45265/44700/45057).

Segments are half-open: `XTAIFEX`'s are `[15:00, 05:00)` and `[08:45, 13:45)`
under its current hours (earlier hours, and no night segment before TAIFEX
opened one, are in `_SESSION_HOURS` in `librae/core/trading_calendar.py`),
so the last day minute starts at 13:44. A minute starting at a close or later
belongs to no bar of that session: resampling drops it with a warning rather
than opening a one-minute stub bar. An adapter whose vendor puts the closing
trades in such a minute folds them into the last one first. An execution is an
instant, not a bar: a fill stamped at a close, or between segments, counts
toward the session that last traded (`execution_session_label`), and that is
the session its ADV budget books; one stamped after a close is logged.

Mitake (三竹) charts differ (a user's observation, unconfirmed by any Mitake
document): they stamp intraday bars at their end and align hourly bars to the
clock, so day-session hourly bars split differently, and bars that do split
alike carry labels one bar length apart.

`MarketDataSubscription` is the immutable raw-data identity: `symbol`,
canonical `timeframe`, resolved `calendar_id`, `session_mode`, `data_source`,
and `instrument_type`. Primary/auxiliary role is intentionally not part of
that identity. `RunConfig.session_mode` supplies its session dimension.
`extended` (the default) means all sessions exposed by the data
source, including regular hours; `regular` excludes prints outside the venue's
regular session (on the TAIFEX calendars, the day segment); `overnight` is
only the segment outside it, which only the TAIFEX calendars define (their
night). `validate_session_mode` in `librae/core/trading_calendar.py` says which
calendar takes which mode. Any mode but `extended` is part of `config_hash`, so backtest caches cannot
reuse a run built from another bar set; `extended` is left out, so a config
that never names a session mode hashes the same as one that sets `extended`.
Stored run bars carry all six
dimensions; run metadata stores the exact primary identities so readers never
fall back to a broad run-level source/type match. Built-in IBKR wiring maps
the generic session value to IBKR's `useRTH` request
flag, rejects `overnight`, and on the TAIFEX calendars also `regular`, since
whether its RTH is the TAIFEX day segment is unverified. Other concrete adapters reject every mode but
`extended` until they can honor it; an
injected callable is caller-owned and must already return bars matching the
configured mode.
Direct `Backtest(...)` construction declares the same identity with its
`primary_subscriptions` keyword, which a multi-symbol frame requires: whether
the symbols' bars start on one grid, which decides how events are ordered, is
read from their calendars. When
`config` is supplied, the resolved instrument routes are authoritative and a competing supplied identity is
rejected. The present event loop accepts one primary timeframe only; auxiliary
frontier ordering is intentionally outside this foundation.

Every normalized row has two UTC facts: `ts` is the canonical bar start and
`available_at` is the earliest instant at which that currently supplied row
version is safe to observe. A late publication or correction can therefore
make `available_at` non-monotonic across increasing `ts`. A provider time later
than the fixed/calendar completion floor is preserved; an earlier value is
rejected. If Librae cannot establish the floor (for example, a calendar-sized
extended-hours bar without a provider publication time), normalization fails
closed rather than inventing one. For extended intraday data, the floor is the
source-declared `available_at`, or the nominal fixed duration from `ts` when it
is absent; the regular-session calendar does not prove provider-specific
after-hours bucket anchors.

IBKR `1d` labels are exchange session dates, not UTC midnight instants. Stock
daily bars therefore require `calendar_id`: the adapter preserves
`session_date`, anchors `ts` at the calendar session open, and adds
`available_at`. Regular-session bars become usable at session close. Because
the generic calendar does not invent vendor-specific after-hours boundaries,
extended-session stock bars use a deliberately conservative
not-earlier-than-next-session-open usability boundary. This is not presented
as IBKR's actual publication timestamp. It can delay the value by one session
but the IBKR adapter and live ingestion cache cannot expose a partial
after-hours daily bar. Caller-owned historical backtest inputs are outside
this adapter policy and still need the general availability-frontier contract.
IBKR native futures daily bars fail closed: their
settlement close may arrive hours later or be revised, so fetch completed
intraday bars and resample by calendar session instead.
The same settlement policy applies to native futures W/M bars. Native IBKR W/M
bars for every instrument also fail closed because their date labels do not
provide a safe availability instant; aggregate normalized daily or intraday
bars with the calendar-aware period boundaries instead.

Calendars own session labeling and resampling boundaries only. The engine
still does not manufacture bars or infer suspensions, vendor outages,
settlement days, or missing observations. The current TAIFEX implementation
uses XTAI trading dates as its holiday-session source, including the days
Librae corrects ahead of an `exchange_calendars` release (see
[Layout](../../architecture.md#layout)); users requiring a
product-specific exceptional closure must provide already filtered data.
Cross-market baskets must provide coherent event labels; broker submissions
remain sequential reductions-then-additions, not exchange-level atomic.
`PortfolioWeights` expresses a desired portfolio state, not a transactional
all-or-none order. Live target legs are replanned only after the previous
broker fill is confirmed, using actual cash and positions, so slippage and
confirmed fill outcomes change the remaining quantities instead of preserving a stale
precomputed basket.

Acknowledgement is not execution: a status alone never changes positions,
and every report commits only its confirmed fill delta, which a part-filled
order's `cancel_pending`, cancelled or rejected report can carry too.
Submitted, accepted, partial and `cancel_pending` orders remain in a durable,
serial queue and are polled before another strategy decision. Repeated
cumulative reports are idempotent; filled quantity, notional, commission,
and tax can only advance. Live fills carry no slippage cost, because the
broker price already embeds it; slippage is measured instead as each order's
signed implementation shortfall, `(average fill − reference) / reference`,
positive when adverse for either side. The reference is the price the order
was sized against when it was planned: a deferred rebalance leg uses the bar
it was re-planned on and a flatten exit the last stored mark, so delay before
planning is not counted. Cancelled/rejected orders halt dependent work. A
placement that raises has one of two outcomes:

- **Definite refusal** (the adapter raised `OrderRejectedError`): the order
  is recorded as rejected, with no lookup, and the alert carries the venue's
  reason. As for any rejected order, an ungrouped order halts the account
  and a grouped leg fails only its group; an `account_fault` refusal halts
  the account either way. A drawdown or flatten exit is the exception (see
  `max_drawdown_rate` below). Nothing stays unresolved.
- **Unknown outcome** (any other exception): the engine looks the order up
  by client id. If it is not found, the whole account halts with
  *Ambiguous Order Placement*, grouped or not, and the order stays tracked,
  so `reset_halt()` refuses until it resolves.

Before an `open`/`add` order is submitted, its requirement is checked against
the broker's free balance in the account currency (`get_balance()["free"]`).
The requirement is the entry's initial margin plus its costs at the limit price
or the last close, less the initial margin that exits queued ahead of it in its
group release (`librae.core.margin.initial_requirement`), so a margin product
needs its initial margin, not its notional. An exit releases its initial
margin, not its proceeds: the free balance already counts its unrealized PnL. The ledger still sizes every order and
is never overwritten: the check never resizes an entry, it only withholds one,
for example when a withdrawal left the account holding less than the ledger.

- An entry the free balance cannot cover, or whose requirement or balance
  cannot be read, is not submitted. Each time, a `decision_skipped` event
  (reason `insufficient_free_balance` or `free_balance_unavailable`) names the
  requirement and the free balance or the error. The alert does too, but only
  once per cause and symbol until a check for that symbol passes or
  `reset_halt()`.
- Nothing halts. The orders queued after it still go out, and a target
  rebalance stops until the next bar's decision.
- A group is checked once, before its first leg is sent, since its legs go
  out serially and withholding a later leg would leave the earlier ones
  unhedged. Its entry legs are charged in full, and only the exits queued
  before its first entry are credited: an exit queued after it has released
  nothing when the entry goes out. A rotation funded by its own exit must
  therefore list the exit first. A group that fails is cancelled whole, exit
  legs included, before anything is sent. Whether a group has sent a leg is
  checkpointed, so after a restart one that had not is still checked and one
  that had is not.
- Ungrouped exits (`reduce`/`close`) are never checked.
- An adapter without `get_balance` skips the check and logs a warning.

While an order remains active, polling still refreshes the OHLCV cache,
heartbeat, and staleness state, but it does not run a new strategy decision.
It still marks the open book on each poll's newest completed bars and checks
`max_drawdown_rate` (below), since a `day` or `gtc` limit with no timeout can
hold decisions for days; the equity curve and periodic status wait for the
next decided bar, and periodic reconciliation for the order to end.
An optional local wall-clock timeout cancels an over-age order, preserves any
confirmed partial fill, and halts dependent work for review. A timeout's
cancel the venue takes without ending the order, such as one answered
`cancel_pending`, keeps the order tracked, and a later cycle fails it as the
timeout would once the venue confirms it ended. A cancel the
engine sent goes out at most once per cycle, and not again while the venue
reports it `cancel_pending`; one the venue turns down, leaving the order
working, is sent again, and so is one whose status a later cycle cannot read
or apply, since the venue may have put the order back to work. A status read
that fails, other than with an answer the executor refuses, fails the cycle
before the order's timeout, and the next cycle reads again. The poll error
names the order: a read the venue left unanswered (`BrokerUnavailableError`)
alerts, and halts only once the reads have failed as long as reconciliation
may go unanswered, while any other failure halts once it persists (persistent
poll errors, below). An order the venue reports `cancel_pending`
on its own is polled until it ends, and is under its timeout again if it
reverts to working. An order still tracked with nothing ending it alerts
**Order Stuck**, naming it and repeating while it lasts, and the engine keeps
waiting rather than cancelling or halting: an engine cancel the venue has not
confirmed a cycle after the one that first found it so, a cancel the venue
started on its own that outlasts the order's timeout, and an order still
working one bar after placement with no timeout, by when the strategy has
skipped a decision behind it. A status report that cannot be read or applied
to its order (a status the executor does not know, another order id, a cumulative
fill that went backwards) leaves the order tracked and under its timeout,
alerts naming it, repeating while it lasts (see the runbook's
[lasting problems](operational-runbook.md#lasting-problems)), and lets the
rest of the cycle run; at startup it still fails closed, unless the order is
past its timeout, which cancels it. While an operator
flatten is pending, the order poll leaves every tracked order to it: the
flatten reads, books and cancels each one, so an order past its timeout, ended
by the venue or filled past a risk limit, or one whose status cannot be read
or applied, does not halt the account first, which would refuse the flatten.
A queued order is dropped, never sent. A request that arrives mid-cycle takes
effect at the next order the cycle reaches.
Operational/error
halts cancel tracked strategy orders. A drawdown
breach instead clears the pending strategy decision and keeps its emergency
reduce/close queue active until broker reports reach a terminal state,
including across restart. Local stop/take-profit parameters remain
simulation-only because they cannot be inferred later from a completed range.
Protective live orders require a broker-native implementation.

Every exposure-increasing live fill is checked again against confirmed
position, gross, and net limits, whether a status read or a cancel's answer
carries it. A breach halts the account, also for a grouped leg whose failure
would otherwise cancel only its group; a flatten submitting its exits is not
interrupted by one, and a halted account's cancels are not checked.

The engine treats `ExecutionPolicy.warmup_periods` (default 720) as both the
retained feature-history window and an all-symbol startup readiness condition.
Initial responses are counted after timestamp de-duplication and source-declared
`available_at` filtering. If fewer usable completed bars arrive, the engine
retries the selected adapter or `warmup_fetcher` with bounded 1x/2x/4x history
requests; a full window that does not reach back to a sim's watermark keeps
doubling until it does, up to its largest replay below. In sim the window must also reach at
least one bar at or before the watermark, so a warmup of one bar cannot skip
the bars in between. It keeps strategy and feature evaluation disabled, leaves event
watermarks unchanged, and emits an edge-triggered `warmup_incomplete` runtime
diagnostic if the window is still short. Once the largest request stops
returning new history, later polls fetch only bars newer than the cache and
repeat the largest request at doubling poll intervals, capped by
`LiveTrader.WARMUP_REPROBE_MAX_INTERVAL_POLLS`; a repeat that finds older
history is retried on the next poll. After every symbol is ready, each poll
asks for the newest few bars and widens the request until it reaches the
newest cached one, so bars that closed while a poll failed, or that a source
held back and released together, are not skipped. Live stops early when the
source answers with fewer bars than asked, as a count-based source then has
nothing older; an IBKR intraday request spans whole days instead, so a hole can
remain there and thin the feature window. A sim replays every bar, so it
widens past a short answer too, until the answer reaches the bar the trading
calendar expects after the cached one; a market closure therefore costs no
wider request. When the source holds nothing back to it within the largest
replay, the sim keeps the bars it holds and does not replay across the hole:
it waits as for a warmup its source cannot fill (`warmup_backfill_exhausted`),
repeats the wider request at the doubling intervals above, and merges only an
answer that bridges the hole. An answer longer than the replay bound below
stops the sim as a backlog instead. A custom
`warmup_fetcher` remains responsible for returning completed observations and
for any DB-first/API gap-filling policy.

This implementation favors
daily/session correctness over high-frequency throughput; lower strategy
frequency reduces load but does not remove clock/order-state synchronization
requirements.

## Trade outcome analysis

`librae/core/metrics.py` is the SSOT for reconstructing analytics lifecycles
from canonical `open`/`add`/`reduce`/`close` events. A position lifecycle is
one per-symbol `0 → N → 0` interval; a realized exit is each `reduce` or
`close`. These are deliberately different populations. Incomplete
end-of-sample lifecycles are reported but excluded from completed-lifecycle
summaries.

Trade analytics require `Mapping[str, pd.DataFrame]`, with one sorted, unique,
timezone-aware OHLCV frame per event symbol. Horizons advance by subsequent
observed bars of that symbol, never by a portfolio-wide row shift. The public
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
it. Full high/low ranges count only between events. On an event bar, analytics
use explicit fill-price state observations because OHLCV cannot establish
whether the bar extrema occurred before or after the fill. Exact intrabar
excursion therefore requires finer-grained data.

## Execution policy, risk controls, and portfolio diagnostics

Fill-field and liquidity assumptions have one typed source:
`RunConfig.execution`. `build_run()` defaults to next-open simulation and a
10% per-symbol bar-volume cap in every mode. Direct `Backtest(...)`
construction resolves the same `ExecutionPolicy()` defaults; unlimited
liquidity therefore requires
`execution=ExecutionPolicy(max_bar_volume_participation_rate=None)`.
When `config=` is supplied, passing a second `execution=` or `risk=` policy is
rejected instead of silently choosing one source.
Backtest/sim enforce configured liquidity caps in the fill model. Live uses
them for request sizing, then lets broker execution reports determine actual
fills. Emergency live exits bypass local caps so the broker owns partial-fill
truth.

```python
from librae import ExecutionPolicy, RiskPolicy, RunConfig

config = RunConfig(
    ...,
    reconciliation_interval_seconds=300,
    market_data_workers=1,
    execution=ExecutionPolicy(
        max_bar_volume_participation_rate=0.1,
        # Optional session-level cap; both fields must be set together.
        adv_lookback_sessions=20,
        max_adv_participation_rate=0.01,
        # Backtest-only whole-book wait for a closed-market execution event.
        max_rebalance_delay_bars=2,
        # Opt in to independent per-symbol residual slicing.
        rebalance_residual_policy="defer_symbols",
        warmup_periods=720,
        # Client-side backstop; see OrderIntent.time_in_force for the
        # broker-native day/gtc/ioc/fok instruction.
        live_order_timeout_seconds=120,
    ),
    risk=RiskPolicy(
        max_position_weight=0.3,  # 30% of latest known equity
        max_gross_exposure=1.2,  # reject targets above 120% gross
        max_net_exposure=1.0,  # reject targets above 100% absolute net
        max_drawdown_rate=0.2,  # liquidate and halt after a 20% drawdown
        max_order_notional=25_000,  # reject larger entry/add orders
        max_limit_price_deviation_rate=0.1,  # live limit-price collar
    ),
    params={"lookback": 20},  # strategy logic only
)
```

`execution`, `risk`, and `params` are separate SSOTs. Putting execution or
risk keys in `params` raises immediately; the engine never reparses a
free-form strategy dictionary for portfolio controls.

Hash-included mappings (`params`, cost overrides, and instrument overrides)
accept JSON-like values only: string keys; `None`, booleans, integers, finite
floats, and strings; plus nested dictionaries, lists, or tuples. Construction
copies and freezes those containers. Arrays, sets, custom objects, non-finite
floats, and non-string mapping keys are rejected instead of being converted to
an unstable string representation. List and tuple inputs with equal content
share one sequence representation; scalar types remain distinct in
`config_hash`.

`RunConfig.runtime.reconciliation_interval_seconds` and
`RunConfig.runtime.market_data_workers` are operational settings rather than
strategy semantics, so they do not change `config_hash`. Fetching is sequential
by default because many vendor SDK
clients are not thread-safe; a value above one opts into bounded per-cycle
concurrency. `LiveTrader.last_cycle_diagnostics` reports per-symbol fetch time,
strategy time, broker-order time, total cycle time, and whether the cycle
exceeded `RunConfig.runtime.poll_seconds`.

- `max_bar_volume_participation_rate`: one cumulative per-symbol volume budget per
  simulated data event across entries, additions, reductions, ordinary
  closes, stops, margin-call reductions, drawdown exits, and terminal exits.
  Next-open, limit, and protective fills use the previous completed bar's
  volume because the execution bar's final volume is not known at their fill
  timestamp. Live planning uses the latest completed
  bar, so this keeps the simulation and live information sets aligned.
  "Previous" means that symbol's own last observed bar, not the previous
  timestamp, so a sparse cross-market panel stays correct — and across a gap
  that bar can be old. Volume is the one stale value the engine does expose to
  execution: the alternative, refusing to trade after any gap, is worse, and
  it caps size rather than pricing a fill. The session-level ADV cap below is
  bounded by `adv_lookback_sessions`; this one is not.
  Missing (NaN) volume rejects the fill. Constrained exits are explicit partial
  fills and retain the remaining position for a later observed bar. Once a
  bar crosses the stop level, the remainder stays an active market exit, even
  when a take-profit crossed at the open filled first; a margin-call reduction
  keeps its unfilled quantity queued the same way. A
  terminal backtest that cannot finish exits raises.
- `adv_lookback_sessions` + `max_adv_participation_rate`: optional session
  capacity budget. ADV is the mean total volume of exactly N completed trading
  sessions before the active session; it never contains active-session volume.
  D1 treats each row as one session. Intraday aggregates observed bars using
  the symbol's `calendar_id`, which is required at startup. Missing warmup
  rejects fills, as does a window containing a session with missing volume. Bar-volume and ADV usage are tracked separately, so available
  quantity is `min(bar cap - filled this bar, ADV cap - filled this session)`.
  This avoids granting the full ADV budget again on every intraday bar. No
  intraday volume-profile estimate is needed: the causal bar-volume reference
  remains the local liquidity constraint. Sim/live
  `ExecutionPolicy.warmup_periods` must retain enough
  bars to cover N full sessions. The pair is disabled by default.
- `max_rebalance_delay_bars`: non-negative backtest/live bound for a
  `PortfolioWeights` deferral. A value of N allows N unavailable completed-bar
  events beyond normal eligibility. It raises on bound exhaustion; backtests
  also raise at sample end. This does not infer holidays: omit a closed
  market's row instead of carrying its OHLCV forward. In backtests, causal
  marks freeze target notionals at first eligibility and resolved legs retry
  explicit quantities without weight drift; a missing-market leg waits for its
  first fresh execution price before quantity is resolved. A newer complete
  target may supersede an older unfilled target without resetting the delay
  budget, and the superseded target is recorded in `runtime_events`. While a
  backtest target is deferred, the strategy may return nothing or a newer
  `PortfolioWeights`; returning `OrderIntent`s raises. Allocation snapshots
  continue to report the last executed target until the deferred target fills.
  In live mode, each broker leg remains serial and non-atomic. After a resting
  leg fills, the next leg waits for one coherent current snapshot and is
  replanned from confirmed cash/positions, close, volume, lagged ADV, and
  current session usage. The delay counter and latest attempted snapshot are
  checkpointed for restart recovery, and strategy evaluation stays behind the
  active target. Independent `OrderIntent`s do not use this target-level delay
  policy.
- `rebalance_residual_policy`: typed portfolio-target behavior. `"discard"`
  is the default and preserves the existing one-bar partial/drop path. `"fail"`
  stages the complete rebalance and raises without committing any position or
  ADV mutation if a residual remains. `"defer_all"` retains volume/ADV
  residuals but waits whenever any residual symbol lacks a tradable side or
  liquidity budget. `"defer_symbols"` retains the same quantities while
  allowing other symbols to fill independently, including when another symbol
  has no bar at initial eligibility. Deferred modes require a positive
  `max_rebalance_delay_bars`. Resolved audit legs include requested, filled,
  and remaining quantity; unresolved legs explicitly report target notionals
  and `awaiting_fresh_price`. Events aggregate phase detail to the durable
  `(timestamp, event type, symbol)` identity. Margin-scaled tails are final only
  after all possible reductions complete, and a protective exit cancels the
  same symbol's remaining target.
- `warmup_periods`: positive batch feature-history retention across backtest
  and live/sim, and the live/sim all-symbol startup readiness count. A request
  for N periods is not assumed to contain N completed observations: bounded
  backfill expands the requested span, and the strategy remains disabled if
  the usable de-duplicated count is still short. It is typed engine
  configuration, not a strategy `params` fallback.
- `live_order_timeout_seconds`: optional live-only local safety timeout measured
  from the persisted wall-clock placement attempt. On expiry the engine first
  refreshes the broker report, requests cancellation only if the order remains
  non-terminal, applies any additional cumulative fill, then fails the order
  as **Order Timeout** once the venue confirms it ended. `None` leaves
  lifetime to the broker, and an order still working a bar after placement
  then alerts **Order Stuck** instead: a default timeout would cancel a `day`
  or `gtc` limit left resting by design. This is a client-side wall-clock
  watchdog, not broker-native time-in-force, and composes with
  `OrderIntent.time_in_force` rather than replacing it: time-in-force governs
  what the *exchange* does when an order can't immediately match; this
  timeout is the engine's own backstop for cancelling a still-resting
  `day`/`gtc` order after N seconds regardless of its time-in-force.

`OrderIntent.time_in_force` (`"day"` / `"gtc"` / `"ioc"` / `"fok"`) sets the
order's lifetime. Leaving it unset (`None`) keeps the default one-event
opportunity and resolves per order type at the broker rather than to one fixed
default: market orders resolve to `"ioc"` (a resting market order is
nonsensical everywhere) and limit orders resolve to `"day"`.

Backtest and simulation model the four values from bar data, which answers two
questions and no more — how many events the order stays eligible on, and
whether a short fill counts:

| `time_in_force` | Eligible for | Short fill on an eligible event |
|---|---|---|
| `"ioc"` | one event | kept; the remainder is cancelled and audited |
| `"fok"` | one event | cancels the whole order, books nothing |
| `"day"` | until the instrument's session ends | kept; no working remainder |
| `"gtc"` | until filled or the run ends | kept; no working remainder |
| unset | one event | kept silently — no lifetime was requested |

"Enough to fill" means this engine's own participation, notional, and margin
limits; book depth and queue position are deliberately not modeled, so this is
not an exchange matching engine. Mainstream bar-based backtesters model order
lifetime but not `ioc`/`fok` at all — librae defines them against the
participation cap it already commits to for every fill.

Two properties are worth stating outright. A market order resolves on its
first eligible event, so its lifetime is vacuous and every value behaves
alike; only a limit order can rest. And only *price* eligibility persists: an
event that priced a resting order and then refused it for an operational
reason (margin, a participation cap, a notional limit) has resolved that
decision and reports its own `decision_skipped` reason, rather than silently
retrying every bar and hiding a standing misconfiguration.

`"day"` expires against the instrument's own trading session via its
`calendar_id`, not a wall-clock day, so a venue whose session spans midnight
keeps its orders alive across it. The lifetime is anchored to the order's
**first eligible event**, not the bar that emitted it: a decision is emitted on
one bar and first executable on the next, so anchoring to the emission would
expire a `"day"` order before it was ever eligible — on daily data, always.
This also matches a broker, which turns an order submitted after the close into
a day order for the next session. An intraday `"day"` limit requires a
`calendar_id` for its symbol, and that is checked on the bar that emits it.
Resting is a simulation concept: in live mode the broker owns the real lifetime
and the engine never rests an order itself.

A resting order is not a commitment the strategy cannot escape. A new decision
for a symbol that already has one **replaces** it — ordinary cancel/replace —
and the superseded order is audited as `resting_order_replaced`. A
`PortfolioWeights` target supersedes every resting order, since it restates the
whole book.

A `group_id` leg may not use `"day"` or `"gtc"`. A group executes atomically
on one event, so a leg that outlived it would break the all-or-none contract;
`"fok"` on an entry leg also needs an explicit quantity, because an order sized
to available margin has no requested amount to fill in full.

Preflight rejects only what this engine cannot express, which keeps a run with
no configured broker venue-neutral. Set `broker` (or
`instrument_overrides[symbol]["broker"]`, which wins) and the venue's own
rules apply from the same preflight, in backtest as well as live: each adapter
declares its supported `(order_type, time_in_force)` pairs as
`SUPPORTED_TIME_IN_FORCE` and enforces that same table when it builds the
order, so what preflight accepts is what the venue call applies. A venue
librae does not know — a caller-supplied adapter factory — is left to its own
adapter at submission.
- `max_position_weight`: ordinary new entries and adds get capped (fills are
  recomputed with commission/slippage/tax after capping). A `fail` target that
  exceeds this structural constraint is atomically rejected. Deferred targets
  execute the permitted quantity and audit/cancel the excess; it is not
  retained as a liquidity residual.
- `max_order_notional`: hard-rejects an individual exposure-increasing open or
  add above this account-currency notional after normal position/liquidity
  sizing. Reductions, closes, and emergency exits remain available.
- `max_limit_price_deviation_rate`: in live mode, rejects a broker-normalized
  limit price whose absolute distance from the latest completed close exceeds
  this ratio. Market orders are unaffected because their execution price is
  not known before submission. Independently of any `RiskPolicy` setting,
  adapter preparation may only round a quantity *down*: a prepared order
  whose quantity exceeds the requested one, drops a limit price, or changes
  the venue symbol halts the account before checkpointing or submission.
  A size the adapter refuses as below the venue minimum
  (`OrderBelowVenueMinimumError`) halts too, except on an ungrouped
  reduce/close: that exit is skipped for its symbol with a `decision_skipped`
  event (reason `close_below_venue_minimum`) and an alert sent once per held
  quantity and risk epoch, and the other orders still go out. A price outside
  the venue's band is a bad order, not a remainder, and still halts. The
  position stays in the ledger because the venue still holds it; see the
  [runbook](operational-runbook.md#unclosable-remainders) for what to do.
  After preparation the order is replayed through the same notional, margin,
  position, and exposure checks as the original request.
- `max_gross_exposure` / `max_net_exposure`: backtest/sim validate every
  complete strategy decision batch (`list[OrderIntent]`, grouped or not, or
  `PortfolioWeights`) against staged post-decision positions before mutation.
  Live validates each request in its actual submission order as well as the
  final portfolio, so a later hedge cannot conceal a transient breach. A
  transition that worsens an already-breached limit is rejected before
  submission, while a risk-reducing transition remains allowed. Live
  additionally checks confirmed fills because broker slippage and partial
  fills can differ from the staged request.
  `calculate_signed_position_notionals()` and
  `calculate_position_weights()` are the shared accounting SSOT used by risk
  validation, backtest snapshots, live post-fill checks, and live diagnostics.
- `max_drawdown_rate`: once detected from a completed bar, backtest/sim queues
  market exits for the run's open positions and fills them at the open of each
  symbol's first bar that starts once the breach was decided (subject to the
  normal volume cap); it never observes a close and
  fills at that same close. Live submits immediate market closes and books only
  confirmed broker fills; a close below the venue minimum is skipped as above.
  Live also checks on every poll while a strategy order works, through a
  state store outage too (see persistent poll errors below), on each
  symbol's newest completed bar, unless an operator flatten is already
  waiting on that order. Like a decision, that check waits while a required
  feed of a held symbol has no usable bar, rather than value one leg of a
  hedge at an old mark; the feed's own stale or not-ready alert covers it. The closes are sized from the book any working
  strategy order leaves, so such an order is cancelled first, as for an operator flatten; while the
  venue has not confirmed it ended, the account is halted owing that
  cancellation, the breach alert names the order, and the closes go out once
  the cancellation completes. The wait is checkpointed, so a restart resumes
  it once startup reconciliation has read the venue's positions and open
  orders and found them matching. The closes are sized only when sent, so any
  halt while they wait, such as a startup read that fails, drops them.
  Sending them alerts their outcome under the breach's title but records no
  second `halted` event.
  An exit that ends rejected, cancelled, or cancelled after its timeout is
  skipped too, with a `decision_skipped` event (reason `close_rejected` or
  `close_cancelled`, carrying the venue's reason) and a **Close Rejected** or
  **Close Cancelled** alert, instead of halting and cancelling the other
  exits. That includes an `account_fault` refusal, since the flatten halts
  the account anyway. An engine halt of the account a flatten has halted, or
  is halting, leaves the other exits working, as `halt()` does: one for an
  exit whose cancel or placement cannot be resolved cancels only that exit,
  through the order poll, which does not halt again for it, while the exits
  queued behind it stay unsent until it ends; one that names no order, such
  as a failed read at a restart, cancels none. One finding the venue's
  positions or open orders differ from the ledger the exits were sized from
  cancels them all; a restart checks both even when a tracked order's status
  cannot be read. An exit a halt ends short of a fill is recorded the same
  way, its cause saying it ended after a cancel the engine requested, or
  while a halt cancelled the account's orders. A
  strategy close that merely carries a recovery reason
  on a running account keeps the normal handling. The breach alert names what
  remains open. The halt persists across restart, emergency exits remain active while halted, and broker orders must
  reach a terminal state before `reset_halt()` is allowed. After operator review, `reset_halt()` starts
  a new risk epoch.
- `LiveTrader.halt(reason)` is the operator kill switch: it persists the halt,
  clears pending strategy decisions, and cancels tracked live broker orders.
  On an already-halted account it only alerts, so recovery exits from a
  drawdown breach or flatten keep working. `reset_halt()` is required after review before new entries resume. It
  refuses while the halt is not yet persisted (below), while a tracked order is
  unresolved, or while an open position lacks a current valuation mark, naming
  the cause and the next action;
  `halt_reset_readiness()` reports the same answer without raising. Live
  mode then re-verifies the broker before the first new decision (see
  [Reconciliation](#reconciliation-live-only)). See the recovery procedure in
  [the operational runbook](operational-runbook.md).
- Persistent poll errors: a poll cycle that raises is retried on the next
  poll, in sim and live. An outage, an error that is or is chained from
  `BrokerUnavailableError` or `StateStoreUnavailableError` (the venue or the
  state store gave no answer), only alerts **Poll Failing** once
  `LiveTrader.CONSECUTIVE_ERROR_THRESHOLD` cycles in a row have failed. A
  state store outage that fails the order poll's writes fails the cycle only
  after its risk checks: the poll still reads and books each order's answer
  but places no queued order, and the post-fill risk check and the drawdown
  breaker run on that book; no decision runs. An audit-queue checkpoint
  that fails so is held the same way. What a halt does then is under halt
  durability below. Any
  other error may be a defect every cycle repeats, such as a decision that
  preflight refuses or a strategy that raises, so that many of them with no
  clean cycle between halt the account with **Persistent Poll Error**,
  carrying the last error as the reason, and cancel its tracked orders. An
  order status read the venue left unanswered is an outage when the adapter
  classifies it ([Broker Adapter Design](../../architecture.md#broker-adapter-design-libraebrokers));
  one it does not classify counts as any other error. While an order status
  read fails, the cycle stops before the drawdown check, so a tracked order whose
  status reads keep failing, outage or not, with no answer between, halts the
  account with **Order Status Unavailable** once they have failed for
  `LiveTrader.RECONCILIATION_UNAVAILABLE_HALT_ROUNDS` reconciliation
  intervals: the span an account with no working order may go unanswered
  before [reconciliation](#reconciliation-live-only) halts it, which a
  working order must not stretch. It also ends refusals no retry clears that
  an adapter classifies as outages, such as a revoked key ccxt reports that
  way (see `CryptoAdapter`). Like the reconciliation skips, that span is not
  checkpointed: a restart reads the head of the order queue and the venue's
  open orders, and halts if either read fails.
  On a halted account failures only alert.
- Halt durability: every halt applies in memory, writes the halt file (live
  only, below) and its checkpoint, and only then cancels, each cancel
  recording itself before it is sent. Every
  tracked order the venue has not confirmed ended gets a cancel, whether its
  last status was `cancel_pending` or could not be read at all; the alert
  names a cancellation that fails and every order still awaiting the venue's
  confirmation. A broker answer that cannot be applied to
  its order (another order id, a cumulative fill that went backwards, another
  quantity) fails the cancellation but never holds its cancel back, since the
  order may still be working, nor the cancels of the other tracked orders.
  Met while a running account finishes a cancel, such as a timeout's after a
  restart, it then halts the account, unless the cancel's own answer applied
  and ended the order, which then ends as any cancel does; an operator flatten
  instead resends that cancel each cycle and waits for the order, since a halt
  would refuse it.
  The cancellation stays owed until the venue confirms every tracked
  order ended: each later cycle retries it before any order work, and a
  failure stops the cycle there, except an answer that cannot be applied,
  which alerts and lets reconciliation run; a repeated `halt()` raises until
  it runs through. A **Halt Cancellation
  Completed** alert follows once no order is tracked. If the checkpoint write
  fails other than in a store outage, nothing is
  cancelled yet, the halt alert still goes out naming the failure, the error
  propagates (to `halt()`'s caller, or as a poll-cycle error), and the run
  stays halted. A drawdown or operator flatten whose exits cannot be queued,
  because queueing writes them first, halts and alerts the same way. Each
  later cycle retries the checkpoint before any order work and stops there
  while it fails; so does a repeated `halt()`, which raises until the write
  succeeds. On success the log records **Halt Persisted**, a plain halt's
  cancellations go out, and a flatten's exits, sent or still queued, keep
  working. `reset_halt()` refuses with `halt_not_persisted` until then. A
  process that exits first restarts halted from the halt file. No halt waits for a store outage (`StateStoreUnavailableError`):
  a cancel adds no exposure, and a drawdown breach or operator flatten would
  leave the book open for as long as the store is down. Once a write meets
  the outage, its cancels, and a flatten's exits, go out without waiting on
  the store again, their rows held in memory for the next checkpoint that
  lands; its alert says `not recorded yet`, and each later
  cycle retries the checkpoint, then goes on with the cancels and exits
  still owed. A restart before a checkpoint lands restarts halted from the
  halt file, then also alerts any position or untracked open order a flatten
  left at the venue. An
  order whose placement write fails was not sent, and is not taken as sent.
- Halt file (live): `LiveTrader(halt_file=...)`, which live mode requires,
  holds every live halt until `reset_halt()`, so a restart stays halted
  whether or not the state store recorded the halt. The halt writes it before
  its checkpoint and cancels, and `request_halt()` before it returns,
  atomically and durably (rationale in
  `librae/live/halt_file.py`). A start whose halt file holds a halt its
  checkpoint does not checkpoint it before any order work, alerts **Halt
  Restored**, and continues as a start into a halt; if that write fails, the
  start fails. A write that fails holds nothing back: the halt alert says
  `halt file not written (<error>)`, and only if the checkpoint also misses
  the halt does a restart resume unhalted from the last checkpoint, sending
  any order still queued in it, its drawdown breaker measuring from the peak
  that checkpoint holds; the alert then says so. A `request_halt()` leaves a
  halt file that already holds a halt as it is; one whose write fails is
  logged by the next cycle, not by the request, which may run in a signal
  handler, and the halt it queued writes again when applied. `reset_halt()`
  removes the file before it changes anything, then writes it back for a
  halt request still queued, which applies after the reset; a removal or
  write-back that fails refuses the reset.
  The reference deployment keeps it on a named Docker volume per deployment
  ([runbook](operational-runbook.md#halt-not-persisted)).
- Audit trail: every halt alert records one `halted` runtime event, so one
  stop can record several: a flatten whose exit fails records the exit's halt
  and its own, and a halt repeated on an already-halted account records again.
  The alert of closes a drawdown breach sends after waiting halts nothing new
  and records none.
  An operator `halt()` of an already-halted account changes nothing and records
  none. Each `reset_halt()` that applies records `halt_reset`, with
  `persisted: false` when the reset's own checkpoint write failed, even if the
  event is written later, and each order group failure
  that leaves the account trading records `group_failed`. `halted` and
  `group_failed` carry the alert's title as `reason` and its cause as
  `message`; `group_failed` also says in `rebalance_stopped` whether it
  stopped a target rebalance. A refused reset stays a `decision_skipped` event
  (`halt_reset_blocked`). How a failing sink is handled is in the
  [callback contract](../../architecture.md#livetrader-callback-signatures-writing-your-own-db-sink-or-notifier).
- Threading: `halt()`, `reset_halt()` and `halt_reset_readiness()` are safe
  from any thread. Each waits for the poll cycle in progress, which lasts as
  long as that cycle's broker and market-data calls, and applies between
  cycles, so it never interleaves with an order submission. Errors stay
  synchronous: a refused `reset_halt()` raises to its caller. `halt()`
  records the halt before it waits, so a cycle that starts first or hangs
  applies it at its start instead. All three, and the pause calls below,
  raise unless `run()` holds the account: in live mode until it has taken its
  leases (a call made while it takes them waits), and once it has shut down.
  Otherwise a second process of the same deployment could write the shared
  checkpoint, cancel orders and alert while the one trading carried on
  unchanged. A `halt()` refused before the leases stays queued, and the first
  cycle of `run()` applies it, as it does `request_halt()`.
- `LiveTrader.request_halt(reason)` records a halt without waiting and wakes
  the loop from its sleep; `run()` maps `SIGUSR1` to it on POSIX. The loop
  applies pending requests first in its next cycle, after any cycle in
  progress, before order work and before a pending `request_flatten`,
  which the halted account then refuses. In live mode it writes the halt file
  before it returns, so a restart before the loop applies it comes up halted
  (**Halt Restored**); in sim a restart drops a pending request.
- `LiveTrader.request_halt_reset()` asks the loop to `reset_halt()` without
  waiting and wakes it; `run()` maps `SIGUSR2` to it on POSIX. The next cycle
  applies it after the halt retry above, even one that fails, and before any
  order work, and alerts the outcome, since no caller waits for an error.
  A reset resolves the **Halted** alert, and live mode re-verifies the
  broker before any new decision as above; if the checkpoint write failed,
  **Store Write Failing** says so, the reset holds only in memory, and the
  error propagates as a poll-cycle error. **Halt Reset Refused** names why nothing changed: the
  readiness refusal, recorded as for `reset_halt()`; another error, which
  also propagates; an account that is not halted, left alone rather than
  having its drawdown peak re-based; or a halt applied while the reset was
  pending. Any halt applied while a reset is pending drops the reset, and one
  requested as it applies lands right after it, so a reset never undoes a
  later halt. A restart drops a pending request.
- `LiveTrader.request_flatten(reason)` is the operator flatten: the same
  close-everything-and-halt as a drawdown breach, with exits carrying reason
  `operator_flatten`. It is safe from any thread because it only records the
  request; the polling loop acts on it at the start of its next cycle, before
  strategy evaluation, after cancelling any working order. A halted account
  refuses it, since a halt can mean the book is not safe to trade from; after
  `reset_halt()` it waits for the reconciliation round that verifies the book.
  A restart drops a pending request. A position with no current mark cannot be
  priced, so its exit is skipped with a `decision_skipped` event (reason
  `close_without_mark`) and an alert. Sim queues the exits for the next
  observed open, as for a drawdown breach. `reset_halt()` is the resume path.
- `LiveTrader.pause_entries(reason)` and `resume_entries()` are the live
  entries-only brake: unsubmitted orders that open or add are dropped while
  reduces and closes go out. Behavior and when to use it instead of a halt are
  in [Pausing entries](operational-runbook.md#pausing-entries).
- Volume-aware slippage (`CostModel.volume_impact_ticks`) is independent of this switch and also defaults to off: as long as volume data is supplied and that market/symbol's `volume_impact_ticks > 0` (set via `market_config.py`/`symbols.py`/`cost_overrides`), slippage scales linearly with the fill's share of that bar's volume, regardless of whether a cap is configured.

The backtest timeframe is inferred independently for each symbol. Every symbol
with enough observations must agree, while sparse histories must remain
aligned to that interval. The union event clock is never used to infer a
faster, synthetic timeframe for staggered markets.

Every `EquityCurvePoint` contains gross exposure, net exposure, concentration,
and one-way turnover (`sum(abs(traded notional)) / ending equity`) for its
event. Gross exposure is the engine's gross-leverage measure. `StrategyMetrics`
aggregates total turnover, average/maximum gross exposure, maximum absolute net
exposure, maximum concentration, and a small full-sample period-return summary.
`AllocationSnapshotPoint` provides attribution-ready target/achieved facts;
return attribution by factor, sector, or decision remains strategy/research
code because the engine has no classification model.

Performance analysis accepts an already-aligned period-return DataFrame.
`summarize_performance()` produces selectable full-sample scalar metrics, and
`compute_performance_series()` produces selectable path metrics. Columns have
no engine-assigned role, so strategies and reference series use the same
contract. Alignment, resampling, annualization, grouping, active-period
selection, attribution, and independent-run aggregation remain caller or
optional-reporting policy. This avoids engine APIs that name a benchmark while
leaving its economically important policies implicit. Examples are in the
[performance analysis guide](performance-analysis.md).

`available_metrics()` returns the static metric names supported by those two
APIs, optionally filtered with `kind="summary"` or `kind="series"`. It performs
no calculation, network discovery, plugin scan, or import of an optional
reporting package. The `DEFAULT_*_METRICS` tuples remain selection defaults,
not the capability boundary, so defaults may later become a supported subset
without making other metrics invalid.

## Position financing cash flows

Backtest bars may contain a `funding_rate` observation, expressed as a decimal
rate for that payment. `funding_mark_price` is optional; the same event's raw
`close` is used when it is absent. Missing rates mean no payment: the engine
never forward-fills them.

`attach_funding_rate(bars, settlements, timeframe=...)` builds the columns, and
the live market-data binding uses it too, so both modes charge a settlement on
the same bar: the bar whose `[ts, ts + timeframe)` contains it, summed when a
bar holds several, or the next bar when it falls in a gap. It also writes
`funding_settled_at`, the bar's latest settlement.

Shadow simulation pays each settlement once, from a perpetual source's
`fetch_funding_rate_history`. It fetches from the last settlement paid, not
from the bars it just fetched, so a settlement published bars late, or one in
bars a restart replays from a `warmup_fetcher`, is still paid. Only that
settlement time is checkpointed, so a restart fetches the settlements again and
pays none twice. The `funding_rate` on sim bars is the per-bar sum, for the
strategy to read, and grows when a later fetch brings a settlement the bar
holds. Fetched sim bars carrying `funding_rate` whose source has no
`fetch_funding_rate_history` are refused before they reach the run, rather than
left unpaid.

A backtest refuses:

- a `funding_rate` without `funding_settled_at`, or one settlement on more
  than one bar (what an as-of join or forward fill produces);
- `funding_rate` on a symbol whose `instrument_type` is not
  `contract_perpetual`;
- a perpetual with no `funding_rate` at all. Running one without funding
  cost means attaching settlements whose rate is `0`.

Funding is applied after the event's confirmed simulated fills and stops, and
before its equity snapshot and strategy decision. Every fill of the bar comes
first, a stop, take-profit or limit reached inside it included, so the position
left after them pays a settlement in that bar wherever inside it the
settlement fell; backtest and sim order it the same way. A settlement published
after sim processed its bar is paid on the next one, alone even when an earlier
settlement in its bar was already paid. Positive rates mean longs pay shorts:

`cash_flow = -side_sign * quantity * mark_price * multiplier * funding_rate`

where `side_sign` is `+1` for long and `-1` for short. Only the confirmed open
quantity at that timestamp participates. Payments update account cash, equity,
returns, and drawdown without changing execution prices.
`FinancingCashFlowRecord` and `financing_cash_flows` retain the kind, rate,
mark, quantity, multiplier, side, and realized cash flow for audit. Each
payment carries the accruing position's `group_id`/`entry_at`, so it is folded
into that round-trip's PnL and return before trade-level metrics run — a
strategy whose edge is carry rather than price convergence is not scored as if
it had no edge.

### Short borrow interest

Bars may also carry a `borrow_rate`, the decimal rate for *that* accrual event
— like `funding_rate` it is applied as given and never annualized by the
engine. Only shorts accrue it:

`cash_flow = -quantity * mark_price * multiplier * borrow_rate`

Borrowing an asset in order to sell it costs interest and the long side
receives nothing in return, so unlike funding the sign never flips with the
position side. A missing rate means "unknown", not "free": it is skipped, never
forward-filled or defaulted to zero.

A perpetual's holding cost is already expressed by funding, so a perpetual bar
must not carry `borrow_rate` or the position is charged twice. Deciding which
instruments borrow belongs to whoever binds the market data, exactly as
`funding_rate` is bound only for perpetuals.

Paper and live broker modes do not apply these research observations. Broker
balances and exchange funding records remain authoritative. This contract
does not add rate fetching, FX conversion, settlement, transfer, or cross-run
netting.

## Account margin

A run is one account whose positions share one margin pool (cross margin);
[the account-level margin ADR](../decisions/2026-12-05-account-level-margin.md) records why.
At a set of marks and a time, `librae.core.margin` values:

- **initial margin**: a spot long is fully paid and requires its market
  value; every other position its instrument's initial terms in force at that
  time, a rate of its mark notional or an amount per contract;
- **maintenance margin**: the market value for a spot long, the maintenance
  terms for every other position;
- **available margin**: equity less initial margin, which
  `ctx.account.available_margin` shows the strategy; less maintenance margin
  instead when that is larger, which only a position grown past its bracket
  cap by price can make it.

The instrument owns its terms, a `MarginSpec` (`basis` `rate` or
`per_contract`, and `initial` and `maintenance` by the time they take effect;
rate-basis terms may carry the venue's notional brackets):

| Instrument | Terms |
|---|---|
| TX, MTX, TMF and symbols naming them | TAIFEX's per-contract schedule, one row per revision ([`taifex_margin.py`](../../librae/config/taifex_margin.py)) |
| any other contract (a perpetual, an unregistered or discovered future, `BTCUSDT_QUARTERLY`) | declared in `instrument_overrides[symbol]["margin"]` |
| spot short | the market's short-sale terms (`us_equity`: Reg T 50% initial, FINRA 30% maintenance); a symbol with no market declares `margin` |
| spot long | none: fully paid |

A declaration holds for the whole run. Flat rates
(`{"basis": "rate", "initial": ..., "maintenance": ...}`) apply at any
notional; a venue that margins by notional bracket, as Binance USDⓈ-M does,
is declared with its bracket table:

```python
instrument_overrides={
    "BTCUSDTPERP": {
        "instrument_type": "contract_perpetual",
        "currency": "USDT",
        "margin": {
            "basis": "rate",
            "brackets": [  # by ascending cap; each floor is the previous cap
                {"notional_cap": 50_000, "max_leverage": 125, "maintenance": 0.004,
                 "maintenance_amount": 0},
                {"notional_cap": 250_000, "max_leverage": 100, "maintenance": 0.005,
                 "maintenance_amount": 50},
                # ... the venue's remaining brackets
            ],
        },
        "leverage": 5,  # optional: the initial rate becomes 1 / 5
    },
}
```

The figures are illustrative: declare the venue's terms (the
[ADR amendment](../decisions/2026-12-05-account-level-margin.md#amendment-2026-12-06-notional-brackets)
maps Binance's bracket fields). A contract with no terms is refused when its
instrument is resolved, a run may not replace a registered spec, and margin
keys in `cost_overrides` or `symbol_cost_overrides` are refused.

- **Brackets**: a position's maintenance is its notional times its bracket's
  rate less that bracket's amount; a position grown past the last cap by
  price stays on the last bracket. The amounts must keep maintenance
  continuous at every cap (zero at zero), or the declaration is refused.
  Live preflight refuses a table looser than the venue's up to the cap the
  leverage allows and warns about a stricter one
  ([which venues](../../architecture.md#broker-adapter-design-libraebrokers)).
- **Leverage** (at least 1, rate basis only): the initial rate becomes one
  over it, never below the spec's (with brackets, one over the first
  bracket's maximum when unset); maintenance stays the spec's. A leverage
  above what the spec allows (one over its initial rate) would loosen it and
  is refused. Live preflight checks the venue holds the contract in cross
  margin at that leverage.
- **Notional cap**: with brackets, a position may be opened only up to the
  cap of the last bracket whose `max_leverage` reaches the leverage, so a
  lower leverage reaches later brackets. An entry past it is skipped as
  `margin_bracket_exceeded`, never shrunk, an unsized `quantity=None` entry
  included (give an explicit quantity or a lower `leverage`); a deferring
  rebalance cancels such an addition, and a fully paid spot long is never
  held to a cap.

Spot without short-sale terms cannot be sold short.

Terms are looked up by stage, the same whether or not the run's bars share
one grid: a simulated fill, and the entry admitted with it, under the terms
in force when its bar starts; everything judged at a decision (the equity
point's margin call, `ctx.account.available_margin`, live order planning and
the free-balance check before an order goes out) each symbol under the terms
in force when its own latest bar started. A run with a bar before a spec's
first terms is refused rather than priced with another period's.

Margin is a requirement on equity and never moves through cash, which is the
wallet balance: a contract's entry pays only its costs and its exits realize
PnL, while spot exchanges its notional, a short sale crediting its proceeds
([ledger contract](../../architecture.md#design-decisions)).

An open, an add, or the opening part of a reversal is admitted only when its
initial margin plus estimated costs fits in available margin, with the
entry's symbol at its fill price and the other positions at the bar's open;
an explicit quantity that does not fit is skipped as `insufficient_margin`,
never shrunk. Closes are never blocked. A grouped decision runs its legs in
order, so an exit leg releases its margin before a later entry needs it, and
fails whole when its entries do not fit.

In backtest and sim, every equity point (after fills, stops and financing, at
the closes the curve records, before the strategy sees the bar) checks the
account:

- **Margin call**: equity below maintenance margin queues `liquidation`
  market exits that bring available margin back to zero after estimated exit
  costs, on a projected account where exits already queued count as closed.
  Positions held on margin go first, worst unrealized PnL first, each by the
  smallest executable quantity that suffices, or the whole position when
  the rest would be too small to close; spot longs are sold, again
  worst first, only for the cash still short once those are all closed. The
  exits fill at each symbol's next open no earlier than the decision, within
  the bar's liquidity budget; the rest of a position keeps its own stop and
  take-profit. Until they fill and equity covers maintenance again, the
  account opens and adds nothing: entries, whether new, pending or resting,
  are skipped as `margin_call`, and a `PortfolioWeights` target or residual
  executes only its reductions, its additions skipped the same way. The
  strategy's closes still fill, each as far as its bar allows, a group's
  without its entries (a roll closes the month it leaves and opens nothing).
  A close and a queued reduction of the same symbol count toward each other:
  a close at the open fills first and the reduction takes only what is still
  owed, and a limit close inside the bar takes only what the reduction at
  the open left owed (`covered_by_liquidation` when nothing is). Each
  queueing is a `margin_call` runtime event. The state is not a halt; sim
  checkpoints it.
- **Bankrupt**: an equity point at or below zero closes every position at the
  next open and halts the account for the rest of the run. Its metrics set
  `bankrupt`: `total_return` and `max_drawdown` come from the raw curve and
  can pass -100%, while the period statistics stop at the last positive
  point.

The check runs once per bar at the close, so a wick that recovers by the close
escapes the call, and a gap fills at the next open. A reduction still queued
when a backtest ends is taken by the end-of-run close.

Live does not compute margin calls: the broker owns them, and a broker
liquidation surfaces as a position mismatch that halts the run.

## Reconciliation (live only)

Startup reconciliation runs automatically when `LiveTrader.run()` starts.
When no order or grouped execution is active, the checks repeat every
`reconciliation_interval_seconds`. Reconciliation is a no-op in sim mode:

- **Orders**: restore the checkpoint first, recover placement-attempted orders
  by deterministic client id, poll tracked orders, then compare the broker's
  open orders on configured symbols. An untracked order is treated as an
  orphan: do not guess ownership or invent a fill; halt for operator review.
- **Positions**: `get_position(PositionRequest)` is called only for this strategy's
  configured symbols; it is not described as a complete account snapshot. A
  restored checkpoint keeps its entry time and accumulated costs, while broker
  side/quantity is a reconciliation assertion. A mismatch or unreadable
  configured-symbol snapshot halts (a periodic round the adapter reports
  unavailable is the bounded exception below). A first run with no
  checkpoint must be flat: broker exposure alone cannot reconstruct the
  engine's cash, accumulated entry costs, or risk epoch, so a non-flat first
  run halts and requires the matching checkpoint or closing that exposure at
  the venue; `request_flatten` closes only positions in the engine's own
  ledger. Crypto spot uses base-asset balance inventory, not the
  derivatives-only positions endpoint. A sell that reduces or closes owned
  inventory is valid; opening or adding a short is refused in every mode (see
  quantity and short feasibility above).
- **Cash** (`_reconcile_cash`, for adapters exposing `get_balance()`): warns
  only, never overwrites. A Telegram alert fires once discrepancy exceeds
  `LiveTrader.CASH_RECONCILE_TOLERANCE_PCT` (default 1%). Broker free/total
  semantics vary by account mode, so blindly overwriting can corrupt a valid
  ledger. A missing capability or unreadable balance is logged explicitly;
  best-effort means non-fatal, not silent. The broker's free balance acts on
  entries at submission instead, withholding one it cannot fund (see
  [the order contract](#related-multi-leg-order-contract)).

A periodic round whose broker read raises `BrokerUnavailableError` (the
adapter's statement that the venue did not answer; see
[Broker Adapter Design](../../architecture.md#broker-adapter-design-libraebrokers))
is skipped instead of halting, because a skipped round is only a longer
interval:

- The next attempt waits the normal interval; the venue is not retried harder.
- An unavailable balance read counts as a skipped round here, although cash
  reconciliation is otherwise best-effort.
- Skips are tracked over the market-data fetch-health window
  (`LiveTrader.FETCH_HEALTH_*`), so an intermittent venue surfaces as well as
  a dead one: one alert when skipped rounds in the window reach the alert
  count, one recovery notice once they fall to the recovery count.
- Only consecutive skips halt, at
  `LiveTrader.RECONCILIATION_UNAVAILABLE_HALT_ROUNDS`, with "Periodic
  Reconciliation Unavailable": every answered round runs a full reconcile, so
  intermittent skips thin coverage without removing it.
- A mismatch, an orphan order, any other read error, and every startup or
  restore read still halt immediately.
- `reset_halt()` starts a fresh window and makes the next cycle run a round
  before any strategy decision, since the operator may have touched the
  account while halted. Decisions wait until a round answers and matches: a
  mismatch or orphan halts again, and an unavailable round is skipped and
  counted as above, retried at the normal interval. Heartbeat and
  market-data monitoring keep running meanwhile, but marks and the
  `max_drawdown_rate` circuit pause until the round matches, so watch the
  book manually during that window.
- Neither the skip history nor that wait is checkpointed: a restart re-runs
  startup reconciliation, which fails closed and serves as the round.

During a run, `ExecutionReport` is the only source that changes the local
position ledger. `execution_runtime_state` atomically checkpoints the cycle
timestamp, per-symbol bar watermarks, pending intent, cash, positions, last
prices, equity peak, halt and entry-pause flags, risk counters,
target-rebalance lifecycle, funding watermarks, and active order queue. The
current runtime-state schema persists scalar account state, the caller-owned `runtime_revision`, and exact/rolling contract
identity nested in active `OrderRequest` values. Only the current
checkpoint is accepted; every older schema requires an explicit external
migration or removal.
Pending strategy decisions use an explicit `order_intents` or
`portfolio_weights` type tag so simulation checkpoints preserve the public
decision variant exactly across JSON storage and restart.
The strategy instance itself is deliberately outside this checkpoint. If
`Strategy.on_bar` raises, the same data event can be retried in the same
process with any instance mutation from the failed call still present. A
process restart constructs a fresh strategy object while restoring the
engine's `period_index` and execution state. Strategies promoted to sim/live
must therefore make `on_bar` retry-safe for an equivalent `Context` and
reconstruct restart-relevant decisions from `Context` plus causal input
history; mutable instance counters, cooldowns, or online estimators are not a
durable trading-state mechanism.
`_STATE_SCHEMA_VERSION` is the single code-level version constant and must be
bumped whenever the checkpoint or any persisted nested dataclass changes
shape; it is not a business/domain version.
`broker_orders` keeps completed
and active order facts for audit/idempotency without growing the checkpoint.
Placement-attempted and its UTC wall-clock timestamp are saved before network
I/O, so an ambiguous placement outcome is looked up rather than blindly
retried, and local order age survives restart. The row's `error` keeps what a
failed placement raised: the venue's reason for a definite refusal, which is
`rejected`, or the error of an unknown outcome, whose status stays unresolved
because the order may still rest at the venue; an unknown outcome's error is
written before the lookup that follows it, since the checkpoint leaves it out.
Venue text is stored with NUL dropped and lone surrogates escaped, which
PostgreSQL would otherwise refuse, and so is a runtime event's detail. A row whose checkpoint write
fails is carried by the next checkpoint that lands, even when the order went
terminal meanwhile and left the snapshot. A row the store refuses while it
still accepts the snapshot is dropped rather than failing every later
checkpoint, a halt's included: it is recorded as an `order_row_rejected`
runtime event, alerts once, and sets `LiveTrader.order_ledger_degraded` for
the rest of the process. A save the store fails with
`StateStoreUnavailableError` (from `librae.integrations`), as the reference
store does for a timeout or lost connection, is an outage instead and keeps
every row carried; a store raises it only when the rows got no verdict.
Analytics callbacks remain
projections; they are not broker fill truth. `runtime_revision` deliberately
does not form part of the checkpoint key; `architecture.md` is the canonical
home for what that key contains.
An existing live checkpoint with a missing or different revision is rejected
without conversion, discard, or overwrite. Selecting its matching old
revision is therefore a valid rollback; adopting a new revision requires an
explicit checkpoint migration or a flat-account reset. This compatibility
check happens during state restoration, before broker reconciliation, order
lookup, or submission. Live mode first holds a PostgreSQL session advisory lock
for `live-account:<account_id>`, then one for the checkpoint key, for the
process lifetime. The account lease prevents a different strategy or
configuration from controlling the same declared account; the checkpoint
lease prevents concurrent mutation of the same restart state. A second owner
fails before broker reconciliation or order submission. Custom durable stores
provide the equivalent `acquire_lease` / `release_lease` contract for both
namespaced keys.

## Data readiness and staleness (live and sim)

Checked on every poll cycle, including while an order is active, not just at
startup.

Freshness is judged against the **next observation's expected close** for that
subscription's own timeframe and calendar, not a fixed wall-clock age. So a
Friday XNYS daily bar is not late until Monday's session closes, a holiday
does not make a feed look dead, and DST moves the boundary with the venue.
`STALE_DATA_TOLERANCE_BARS` is bounded publication slack applied *after*
that boundary — wall-clock on purpose, because it models a feed publishing a
completed bar late rather than extra market time. `librae/core/readiness.py`
holds the evaluator; it is pure, so backtest and live reach the same verdict
on the same fixture.

`session_mode` defaults to `extended`, so an observation outside the regular
session is the common case rather than an edge case. It anchors on the next
regular segment, not on a bare interval — otherwise the weekend behaviour above
would be lost for the default configuration. The boundary is a deadline, not a
prediction, so resolving a post-market bar to the next segment is deliberately
lenient: it cannot make a healthy feed look dead.

Segments are half-open on every calendar, so a period ending at a segment
close is followed by one in the next segment or session. The invariant that
holds everywhere is that the next close must be strictly later than the
current one; when the first candidate is not, the segment ended at that
boundary and the next observation completes in the next segment: the TAIFEX
day segment after the 05:00 night close, the afternoon after a lunch break.
Resuming at the next session instead would leave a stall in the rest of this
one unnoticed. A boundary resolving to the observation's own close would make
a healthy feed look permanently stale.

If the calendar cannot answer at all, freshness degrades to the bare interval
rather than raising — staleness monitoring exists to catch a dead feed and must
not itself become a way for a poll cycle to die. That is logged once per
subscription, because it means weekend and holiday awareness is lost there.

Both live and sim fail closed on a stale frame: it never reaches the strategy
or the broker. Simulation runs against a live feed too, so an observation past
its expected close means the same thing there. Backtest is unaffected — it
replays history, where staleness relative to wall clock has no meaning, and
never reaches the poll cycle.

A stalled feed is judged the same way whatever adapter serves it, and only
judged: the engine never restarts a run for staleness or failing fetches.
From the engine a frozen connection looks like a quiet market, and a
stateless source failing through a venue outage or a rate limit would gain
nothing from a restart but a startup reconciliation against a venue still
down.

- Freshness is judged every poll once a symbol is warmed up, a failed fetch
  on the cached frame it falls back to. The crossing into stale alerts
  **Stale Data** and records a `decision_skipped` runtime event with reason
  `market_data_stale`, once per episode.
- Only an answer not judged stale resets the failure count, so a feed that
  alternates errors with its last good frame still reaches **Market Data
  Fetch Failed**.

A restart is the fetcher's call. One whose stateful session or stream is
gone for good raises `BrokerSessionLostError` (`librae.integrations`). The
first one from a required symbol, primary or auxiliary, locks the run: no
later answer unlocks it, since a cache, a warmup or a backoff says nothing
about the session. From that cycle on no strategy decision is made and
no order is placed: queued orders, and the exits of a flatten waiting on its
halt's cancels, stay in the checkpoint for the next process to send after
startup reconciliation. Periodic reconciliation stops too: a read failing on
the dead session would halt an account the next process reconciles anyway.
Between poll cycles the run then exits: **Broker Session Lost** alerts, no
clean stop is recorded, and the supervisor starts a new process, which logs
in afresh and restores state as after any crash. Before exiting:

- an operator's pending flatten, which cannot go out on a lost session,
  becomes a halt (`flatten not executed: broker session lost — <reason>`),
  and pending halts are applied, both to the halt file and the checkpoint;
- a failing checkpoint is written again. While it still fails the run keeps
  going, alerting once, until `LiveTrader.SESSION_LOST_EXIT_DEADLINE` after
  the loss, and then exits anyway, its alert listing the orders the
  checkpoint lacks.

An optional symbol's lost session is only a failed fetch.

`RunConfig.optional_symbols` names the subscriptions a strategy can run
without. Every other subscription is required and blocks strategy evaluation
until it has a usable observation; reconciliation, order monitoring and
heartbeat keep running while it is held.
An optional subscription is stepped over with a diagnostic and cannot hold the
warmup gate either. It is a run policy rather than instrument or subscription
identity — the same instrument can be load-bearing for one strategy and a
nice-to-have for another — and it affects results, so it is part of
`config_hash` (sorted, since membership has no observable order). The primary
symbol cannot be optional: it is the default symbol for bare intents and the
run's cadence anchor. Set it in the strategy config as a top-level
`optional_symbols:` list, or pass it to `RunConfig` directly.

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

## OHLCV audit delivery

The runtime advances its watermark and lands the checkpoint before the audit
row is written, so without a queue a failed write would be lost outright: the
writer treats an equal row version as an idempotent no-op, and nothing else
re-delivers it.

A sink that declares `durable_ohlcv_delivery = True` gets at-least-once
delivery. The row is queued in the checkpoint before it is offered and removed
only once the call returns, so a failed write retries on the next cycle and a
crash between acceptance and acknowledgement replays after restart. Duplicate
delivery is harmless because the writer stores each row version once. Each
queued row carries `observed_at`, when the engine first received that version,
so a retry or a replay after restart records when the bar arrived rather than
when the database came back. The first-party TimescaleDB path declares this
and writes `run_bars`; a retry never re-runs a strategy decision or a broker
order, because it is a persistence concern only.

Each decision also offers, for each symbol it advances, the bars of its
window that no earlier decision of that symbol read: the whole window at a
start, bars that arrived while warmup was short, catch-up bars a live run
stepped over. It does so after the decision's orders go out, so recording
never delays one. After a restart, the fetch offers the window the last
decision before it read, to backfill rows a crash kept from the table; older
bars it fetched are left out, since a fetch can reach further back than any
decision read and a crash can lose only that last window. Neither is
queued, since either can run to thousands of rows; they go to `on_ohlcv_batch`
as one call per symbol when the sink provides it. A refusal is logged, the
rest is skipped, and the cycle still decides its new bar. A later version of a
bar already decided is rare and is what the audit keeps, so it rides the
queue; a burst of them is flushed whenever the queue fills, so a healthy sink
loses none to the bound. A sink with `on_ohlcv_batch` takes queued rows of one
symbol in one call, so a burst does not hold the decision for a write per row;
a durable sink's batch path must raise on a failed write, as `on_ohlcv` does,
and declare `durable_ohlcv_delivery` too, or the constructor refuses it.

Any other callback keeps the documented best-effort contract: it is invoked,
its failure is logged, and nothing is queued. The engine cannot acknowledge on
a caller's behalf, and queueing would grow the checkpoint for work it can
never retire.

A durable sink must let its failure propagate. A sink that declares durability
and then swallows its own errors returns normally, which the engine reads as
acknowledgement — the row is dropped and the queue never engages.

The queue is bounded, and reaching the bound drops loudly rather than halting.
Each dropped row is recorded as a `decision_skipped` runtime event with reason
`ohlcv_audit_delivery_failed` and its full identity, an alert fires once, and
`LiveTrader.ohlcv_audit_degraded` reports the condition until delivery catches
up. Trading continues: these are OHLCV bars, the most recoverable data in the
system — a gap's values can be re-fetched from the source, though not when the
run received them, and nothing in the book depends on it, so stopping the book
to protect it would cost more than it saves.

Both the stale alert and the not-ready alert are edge-triggered: one
diagnostic when the condition starts and one when it clears, not one per poll
cycle.

Live also does not replay an outage backlog into the market. If a fetch returns
multiple bars newer than the durable watermark, only the latest completed bar
is evaluated and the skipped count is alerted. Sim continues to replay every
uncommitted bar, up to `LiveTrader.SIM_REPLAY_MAX_BARS` of them (a week of
one-minute bars). The bound counts bars because it bounds the catch-up cycle,
so a short warmup does not shrink it; a wall-clock span would refuse a tiny
backlog that waited out a long market closure. A larger backlog stops a sim's
evaluation until restart, as `Shadow replay backlog exceeded` logs. The optional `clock` constructor dependency exists to make
time-based integrations deterministic; production defaults to UTC now.

## Sim monitoring

```python
from librae.orchestration.live import build_live_trader

trader = build_live_trader(
    strategy=MyStrategy(),
    feature_fn=prepare_signals,  # the same ETL pipeline
    config=config,  # a RunConfig (usually built via librae.orchestration.cli.build_run())
    # options is the companion RunOptions returned by build_run().
    database_enabled=options.database_enabled,
    telegram_config=options.telegram_config,
)
trader.run()
```

The factory composes built-in adapters and, when enabled, TimescaleDB and
Telegram. Advanced callers construct `LiveTrader` directly and inject
`adapter`, `order_adapter`, analytics callbacks, `alerts`, and `state_store`
independently. The engine never selects these implementations from config.

## Mode comparison

| | Backtest | Shadow sim (`mode=sim`) | Paper broker (`mode=live`) | Live broker |
|---|---|---|---|---|
| Data source | historical OHLCV | polled OHLCV | broker/vendor OHLCV | broker/vendor OHLCV |
| Decision timing | completed T | completed T | completed T | completed T |
| Execution timing | simulated on eligible T+1 | simulated on eligible T+1 | submit after T decision | submit after T decision |
| Fill truth | raw T+1 bar + `CostModel` | raw T+1 bar + `CostModel` | paper `ExecutionReport` only | broker `ExecutionReport` only |
| Funding truth | supplied timestamped bar observations | settlements from the source's funding history | broker/exchange balance and records | broker/exchange balance and records |
| Non-final order | one-bar intent expires | one-bar intent expires | durable cumulative order lifecycle | durable cumulative lifecycle; optional local timeout/cancel |
| Restart | new run | restore when state is enabled | restore and reconcile | restore and reconcile |

## Use-case capability matrix

Use this matrix to select an engine workflow, then apply the
[strategy readiness checklist](strategy-readiness.md) before
promoting a strategy between research, shadow simulation, broker paper, and
live capital.

| Use case | Backtest | Shadow sim | Paper/live execution |
|---|---|---|---|
| Single asset | Supported research | Simplified bar simulation | Broker-confirmed lifecycle; adapter/account readiness is external |
| Related multi-leg execution | Synchronous `group_id`-tagged OHLCV approximation | Synchronous approximation | Serial per-leg submission; a failed leg cancels its group only, other groups unaffected |
| Portfolio optimization | Strategy-owned optimizer; configured candidate universe with point-in-time eligibility | Simplified sequential basket | Confirmed-fill replanning; sequential and non-atomic |
| Asset allocation | Supported within one account/data-event boundary | Simplified | FX, income, corporate actions, and settlement remain unsupported ledger features |
| Cross-account arbitrage | Separate independent runs; no synchronized engine contract ([why](../decisions/2026-09-09-one-run-owns-one-execution-venue.md)) | Same | Strategy-owned external orchestration; no shared funding or atomicity |
| Dynamic stock universe | Point-in-time selection within a predeclared candidate superset | Same predeclared universe | No runtime symbol add/remove, subscription changes, or automatic warm-up |
| Short borrow/funding | Timestamped perpetual funding; borrow costs remain upstream | Same funding contract | Broker/account responsibility; no engine borrow/locate ledger |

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

