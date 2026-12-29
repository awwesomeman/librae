# Config API

Part of the [architecture](../../architecture.md).

## Contents

- [Engine configuration and repository options](#engine-configuration-and-repository-options)
- [MarketConfig (market costs)](#marketconfig-market-costs)
- [Default slippage](#default-slippage)
- [Per-symbol overrides (`RunConfig.symbol_cost_overrides`)](#per-symbol-overrides-runconfigsymbol_cost_overrides)
- [TelegramAdapter (notifications)](#telegramadapter-notifications)
- [LiveTrader callback signatures (writing your own db sink or notifier)](#livetrader-callback-signatures-writing-your-own-db-sink-or-notifier)
- [parse_with_config (CLI + YAML merging)](#parse_with_config-cli--yaml-merging)
- [run_strategy (one strategy definition for every mode)](#run_strategy-one-strategy-definition-for-every-mode)

> For installation extras and environment-loading behavior, see [Getting started](../getting-started.md). This section is the internal code-level Config API.

## Engine configuration and repository options

`RunConfig` contains only inputs that define engine behavior, results, or live
runtime policy, plus an optional free-text `description` of the strategy
(`strategy.description` in `config.yaml`) for people reading the run. The
description is stored with the run and left out of `config_hash`, so editing it
neither reruns a cached backtest nor changes a live checkpoint's key.
`librae.orchestration.cli.build_run()` returns it together with a
`RunOptions` value for repository-owned behavior such as TimescaleDB wiring,
dry-run notification suppression, caller-owned backtest revision, and
replacement of an existing cached run. Direct library users can construct
`RunConfig` without importing the orchestration package.

## MarketConfig (market costs)

Default source: `librae/config/market_config.py`'s built-in registry; you can also bypass it entirely and pass in your own (common when using librae as an external package):

```python
from librae.config.market_config import get_market
from librae.core.cost_model import CostModel

market = get_market("crypto")            # → MarketConfig (from librae's built-in registry)
cost_model = CostModel.from_market(market, multiplier=1.0)

# Or: register your own markets, with no dependency on librae's built-in registry
my_markets = {"my_market": MarketConfig(name="my_market", commission_rate=0.001, ...)}
market = get_market("my_market", markets=my_markets)
cost_model = CostModel.from_config(config, markets=my_markets)
```

## Default slippage

Slippage per side is `slippage_rate` × notional plus `slippage_ticks` ×
`tick_size` × quantity × multiplier, plus `volume_impact_ticks` × `tick_size` ×
the fill's share of the bar volume × quantity × multiplier. The futures and
equity markets default to ticks and crypto to a rate, all without volume
impact; the values are in `librae/config/market_config.py`.

Setting `slippage_rate` or `slippage_ticks` in `cost_overrides` or
`symbol_cost_overrides` replaces the market's whole default of the two, so
`slippage_ticks: 2` with `tick_size: 0.1` charges exactly two ticks of 0.1.
Between the two overrides each field is resolved on its own: a run-wide
`slippage_ticks: 2` and a symbol's `slippage_rate: 0.0003` both apply and add,
and that symbol sets `slippage_ticks: 0` to pay the rate alone.
`volume_impact_ticks` never replaces the default; it adds to it.

Crypto's basis:

- **Unit: mainstream practice.** A tick is a different share of the price in
  every pair, so one number of ticks cannot fit the market. LEAN's
  [`ConstantSlippageModel`](https://github.com/QuantConnect/Lean/blob/master/Common/Orders/Slippage/ConstantSlippageModel.cs),
  backtrader's
  [`slip_perc`](https://github.com/mementum/backtrader/blob/master/backtrader/brokers/bbroker.py),
  vectorbt's
  [`slippage`](https://github.com/polakowo/vectorbt/blob/master/vectorbt/portfolio/nb.py)
  and zipline's
  [`FixedBasisPointsSlippage`](https://github.com/stefan-jansen/zipline-reloaded/blob/main/src/zipline/finance/slippage.py)
  take a share of the price. NautilusTrader's
  [fill models](https://github.com/nautechsystems/nautilus_trader/blob/develop/docs/concepts/backtesting/fill-models.md)
  slip by ticks, using each instrument's own.
- **Value: Librae's choice.** There is no mainstream crypto figure: LEAN,
  backtrader, vectorbt, NautilusTrader and
  [freqtrade](https://github.com/freqtrade/freqtrade/blob/develop/docs/backtesting.md)
  charge none unless configured. The value is the one default among them that
  is not zero, zipline's for equities. One snapshot of Binance's spot and
  perpetual order books on 2026-12-29 put a 10,000 USDT market <!-- date-ok -->
  order, against the mid price, at under 0.1 bps for BTC and ETH, 1 to 2 bps
  for SOL and DOGE, and 12 to 75 bps for ten of the eleven pairs sampled
  outside the 50 largest by volume.
- **Limits.** The default therefore overcharges the largest pairs and
  undercharges thin ones, and does not grow with order size. Set
  `slippage_rate` per symbol from the pair's own book when a result depends on
  it.

A backtest and a sim resolve this default through `CostModel.from_config`.
Live fills carry no slippage cost; there the estimate sizes real orders and
checks their funding, and crypto keeps a reserve in ticks. That reserve is what
`get_market("crypto")` holds, so a `CostModel.from_market` built from it charges
ticks too: for a direct `Backtest`, set `slippage_rate` on the model it is
given.

## Per-symbol overrides (`RunConfig.symbol_cost_overrides`)

`CostModel.from_config(config, symbol=...)` resolves one symbol's cost model with priority: explicit `override=` > `config.symbol_cost_overrides[symbol]` > `config.cost_overrides` (run-wide fallback) > the symbol's registry entry or product (`multiplier`: `spot` auto-1.0, `contract_*` required-explicit; optional `tick_size`; `commission_per_contract`) > market-level defaults. `commission_per_contract` has no market-level value: a symbol pays its product's fee, and a `tw_futures` symbol with no product raises until an override sets the fee; other markets default to 0. `symbol` defaults to `config.symbol` (`symbols[0]`) when omitted.

In a multi-symbol run, a run-wide `cost_overrides` `multiplier` or `tick_size` only fills in for symbols without their own value: one that differs from a registered symbol's or its product's value is refused at `RunConfig` construction unless `symbol_cost_overrides` sets that symbol's, since contracts in one run rarely share economics (TXFR1=200, MXFR1=50). A single-symbol run keeps the priority above.

`Backtest.__init__` calls this once per symbol in the run (not just `config.symbol`) whenever `config=` is used and no explicit `cost_model=` override is given — a multi-asset run mixing symbols with different multipliers (e.g. `tw_futures`: TXFR1=200 + MXFR1=50 in the same run) gets each symbol's own multiplier automatically, not just the first symbol's applied to everyone.

```python
config = RunConfig(
    ...,
    symbols=["TXFR1", "MXFR1"],
    market="tw_futures",
    symbol_cost_overrides={"MXFR1": {"commission_per_contract": 25.0}},  # just this one symbol
)
```

A futures product (a root such as TAIFEX's `TX`) declares once what all its
contracts share: market, instrument type, venue security type, currency,
calendar, multiplier, tick and quantity rules, margin, and the per-contract
fee, plus a default exchange a route may change (`ProductInfo` in
`librae/config/symbols.py`). A symbol of a built-in product sets
`instrument_overrides[symbol]['product']` and only its own route; a
registered symbol's product cannot be changed, and an override may not change
a product's specs or margin (its per-contract fee, a broker rate, may differ). Products are keyed by the
exchange's code, never parsed from the symbol.

This is the mechanism for registering a symbol librae doesn't know about (`pip install`ed with nothing to edit, or a one-off backtest) — `symbol_cost_overrides={"MYSYM": {"multiplier": 1.0}}` needs no file, no path parameter, nothing beyond the `RunConfig` you're already passing to `Backtest`/`LiveTrader`.

A direct `Backtest` (no `RunConfig`) takes the same declarations through its
`instrument_overrides` keyword and resolves each symbol by the same rules, with
its passed cost model and account currency in place of the config's. A symbol
neither registered nor declared is refused: without an instrument type the
engine cannot tell a continuous futures series, which must not be held through
a roll, from spot.

Routing metadata is intentionally separate from accounting overrides:

```yaml
strategy:
  symbols: [SOLUSDT]
  account:
    account_id: binance_main
    currency: USDT
    initial_cash: 10000
  market: crypto
  data_source: binance_spot
  broker: binance           # explicit execution choice; no symbol fallback
  instrument_overrides:
    SOLUSDT:
      data_adapter: crypto
      venue_symbol: SOL/USDT
      instrument_type: spot
      currency: USDT
      quantity_step: 0.001
      min_quantity: 0.001
  symbol_cost_overrides:
    SOLUSDT:
      multiplier: 1
```

A contract with no registered product or spec also declares its
venue's margin terms under `instrument_overrides`, for example
`margin: {basis: per_contract, initial: ..., maintenance: ...}`; it is refused
without them. For a rolling route, omit `contract_month` and set
`continuous_alias: true`. For two expiries, configure two unique canonical
symbols (for example `ES_202609` and `ES_202612`); no code infers expiry from
those names.

`RunConfig.data_source` names the run's one source, or `multi` for a run
mixing sources, and construction refuses it when a symbol resolves elsewhere,
instead of letting the registry's value win unnoticed. `multi` names no
source, so under it an unregistered symbol must set its own `data_source` in
`instrument_overrides`, and no symbol may set `multi` there. A registered
symbol's `data_source` labels its bars, and for a crypto symbol its
`instrument_type` and `venue_symbol` pick the market orders go to, so an
override that changes any of the three must state all three: the inherited
ones would describe a different instrument than the overridden ones, and
the bars, their label and the order market would disagree. Its
`data_adapter` fetches the bars `data_source` labels, so changing the
adapter must state all three as well.

`quantity_step`, `min_quantity`, `min_notional`, and a fixed `price_increment`
are stable, cross-mode execution facts. The core rounds quantities down before
margin, liquidity, and risk checks, keeps a reduction from leaving a remainder
below the minimum, snaps every held, queued and remaining quantity and every
broker fill to the step grid where it is written, refusing one off the grid as
a data error (`on_quantity_grid`), applies the entry minimum notional, and
rejects explicit prices outside a configured fixed grid so a backtest cannot
fill an order that live planning already knows is impossible. Cost-model
`tick_size` remains an execution-cost approximation, never price-grid
authority. Adapters may impose more specific current venue rules and their
prepared request is validated again. Dynamic exchange precision,
minimum-notional discovery, and price-band tick schedules stay adapter-owned
rather than being frozen into `SymbolInfo`.

`SymbolInfo.can_short` is the same kind of fact: spot is sold short on margin,
so it is false for a spot symbol without short-sale terms, such as crypto
spot, whose orders sell owned inventory and which `CryptoAdapter.prepare_order`
refuses to open short. Decision preflight rejects a short intent or negative
target weight on such a symbol in every mode, and restoring a runtime
checkpoint whose pending decision does so fails; `us_equity` spot (Reg T and
FINRA terms) and contracts short normally. A config's `market` is a
declaration for every unregistered symbol that does not override it, so one
declared spot in a crypto run is refused; a direct `Backtest` has no run-wide
market, so a spot symbol declared there without its own `market` shorts only
on the `margin` terms it declares.

For a live run, set one run-wide `broker` or compatible per-symbol
`instrument_overrides.<symbol>.broker` values. Registered symbol metadata may
supply market/data identifiers and contract economics, but never selects an
execution broker. An unregistered live symbol must explicitly declare
`instrument_type` and `currency`; a future with a `security_type` of `FUT`
also declares its `exchange`. These are execution/accounting facts,
so they are not guessed from multiplier, market name, or ticker shape.

One run maps its single account to one order-adapter instance and venue. This
also excludes mixing Binance spot and USDS-margined derivative clients in one
run, even though both use the same broker name. Separate broker accounts,
incompatible product venues, or currencies require separate `RunConfig` and
runner instances so reconciliation cannot double-count balances or imply
shared funding. Market-data adapters remain independently configurable per
symbol. A caller may group runs for UI or database reporting, but combined PnL,
Sharpe, drawdown, and reporting-currency conversion remain caller-owned.

## TelegramAdapter (notifications)

Source: behavior is configured from the caller's `config.yaml` `telegram:`
block (held by `RunOptions.telegram_config` and passed explicitly to the
orchestration factory), and secrets come from environment variables.
`librae.orchestration.live.build_live_trader()` builds this reference notifier
and wraps it in the run's `Alerts`, with the time zone the
environment names; `LiveTrader` only receives the resulting object.

```python
from librae.notifications.config import TelegramConfig
from librae.notifications.telegram import TelegramAdapter, TelegramCredentials

config = TelegramConfig.from_dict(yaml_dict.get("telegram", {}))
creds = TelegramCredentials.from_env("TELEGRAM")
adapter = TelegramAdapter(config=config, credentials=creds)
```

`TelegramAdapter` is only the transport: it sends plain text to the strategy
chat (`telegram.chat_id`, else `TELEGRAM_CHAT_ID`) or the ops chat
(`TELEGRAM_OPS_CHAT_ID`, else the strategy chat), silently when asked. It is
on whenever the token and a chat are set; `telegram.enabled: false` turns off
the strategy chat only, so ops alerts still go to `TELEGRAM_OPS_CHAT_ID`.
Without that variable, such a strategy sends nothing.
Which events are pushed, to which audience, how loud and in what words is
the engine's `librae/live/alerts.py`, behaviour the
[operational runbook](../guides/operational-runbook.md#alert-delivery)
describes; it is not configuration.

## LiveTrader callback signatures (writing your own db sink or notifier)

`LiveTrader`'s constructor injection points (summarized in `docs/guides/optional-infrastructure.md`) use small protocols or exact callback aliases. They are defined in `librae/live/interfaces.py`, `librae/live/executor.py`, and `librae/live/state.py`. This table is the actual call signature for each.

| Param | Called as |
|---|---|
| `adapter` | callable `adapter(symbol, timeframe, limit, *, drop_incomplete=False) -> pd.DataFrame`, a concrete object with `fetch_ohlcv`, or a per-symbol mapping; UTC `ts` + OHLCV are required and extra point-in-time columns are preserved |
| `on_bar` | `on_bar(run_id, ts, account_id, currency, equity, drawdown, period_return, gross_exposure, net_exposure, concentration, turnover)` — the equity callback, once per point; a start decided again calls it again with the point rewritten, and a bar decided late does not call it ([Data acquisition and ownership boundary](data-ownership.md#data-acquisition-and-ownership-boundary)) |
| `on_position_event` | `on_position_event(event, sequence)` — an `OrderEvent` plus its restart-stable sequence; fires on open/add/reduce/close, in live only after a checkpoint holds the fill. A simulation calls it before that checkpoint, so a failed call, or a crash before the checkpoint, makes the call again with the same sequence, and a sink must be idempotent on it. A failed call propagates by default. A sink that declares `durable_position_event_delivery = True` instead has a failed event kept and offered again, in sequence order, every later cycle, so it must be idempotent on `sequence`. A live checkpoint holds each event of its fills that such a sink has not accepted, so after a crash at any point the next start offers it, under the same sequence; a simulation keeps the queue in memory, so a crash drops it. Without the declaration, a live crash between the checkpoint and the call loses the event, and its sequence is not used again. The first refusal sets `position_event_delivery_degraded` and alerts once; the flag clears after `POSITION_EVENT_RECOVERY_CYCLES` clean poll cycles, and only then can it alert again. An event refused for `MAX_POSITION_EVENT_ATTEMPTS` poll cycles, or the oldest once the queue passes `MAX_PENDING_POSITION_EVENTS`, is dropped, so one event the sink never accepts cannot hold back later ones. A dropped sequence is always logged and listed in `dropped_position_event_sequences` for the process; it is also offered as a runtime event, which a runtime-event sink on the same unavailable database will not keep |
| `on_financing_cash_flow` | `on_financing_cash_flow(cash_flow)` — a `FinancingCashFlow`; simulation only. A [late funding payment](../guides/engine-usage/accounts-and-margin.md#position-financing-cash-flows) has the `ts` of the bar it charges, which can be before earlier calls'. A failed call, or a crash before the next checkpoint, makes the call again with the same symbol, `kind` and `ts`, so a sink must replace on them |
| `on_runtime_event` | `on_runtime_event(event)` — a `RuntimeEvent`; operational audit trail (state restoration, skipped decisions, halts, halt resets, group failures, simulated margin calls), not a fill. The `state_recovered` of a sim run that continues another (`runtime_revision` below) adds `continued_from`, that run's id, `opening_equity`, the equity taken over, and where that run's account ends: `event_sequence`, its last fill taken over, `last_point`, its last equity point (null before any bar), and `financing_from`, by kind and symbol the first payment time not taken over. The new run makes anything later again, so a sink removes it from the old one, and opens the new run's equity curve with the equity taken over, for which `on_bar` is not called, as the reference sink does (`timescale_writer.save_run_continuation()`). A sink that raises for this event stops the start, and the next one continues the same run. A halt, reset or group failure is offered only after it has happened, stamped with the wall clock, and a failed call for one is logged, never raised. One recorded while the checkpoint is failing is held in memory and offered once a checkpoint lands, so a sink on the same database does not drop it; shutdown offers it or logs it as dropped, and a crash before then loses it, even from a run that restores halted |
| `on_ohlcv` | `on_ohlcv(symbol, timeframe, bar, ts)` — audit projection; `bar` includes OHLCV, `available_at`, and `observed_at`, when the engine first received that version. Best-effort by default: a failed call is logged and not retried. A sink that declares `durable_ohlcv_delivery = True` instead gets at-least-once delivery — the row is queued in the checkpoint before it is offered and dropped only once the call returns, so a failed write or a crash replays it. Sinks must be idempotent either way, and the queue is bounded: reaching the bound drops loudly — each dropped identity is recorded and `ohlcv_audit_degraded` reports it — rather than halting the book for data that is re-fetchable |
| `on_ohlcv_batch` | `on_ohlcv_batch(symbol, timeframe, bars)` — optional many-bar path of the same sink, `bars` being `(ts, bar)` pairs in ts order; the engine uses it for a decision's unrecorded window and a restart's re-read, which can run to thousands of bars, and otherwise sends them through `on_ohlcv` one by one. Only valid with `on_ohlcv`. Best-effort: a failure is logged and the rest skipped. A durable sink's queued rows also go through it, a run of one symbol's rows per call, so it must raise on a failed write as `on_ohlcv` does, and must declare `durable_ohlcv_delivery` as well: the constructor refuses one that does not |
| `on_signal_outcome` | `on_signal_outcome(symbol, ts, signal, price, inputs=...)`; exits pass an extra `signal_type="exit"` kwarg; `inputs` is the bar's validated [signal inputs](database.md#signal-inputs) or None |
| `on_heartbeat` | `on_heartbeat(run_id)` |
| `on_stop` | `on_stop(run_id)` — once, after the lease is released, when `run()` returns from a stop request or its iteration limit; never when the loop ends in an exception, and not when startup fails. A failed call is logged and dropped |
| `on_performance` | `on_performance(run_id, account_id)` after a close/reduce/funding event and the current equity callback; also for the run a sim run continues, once that one's account has ended |
| `warmup_fetcher` | `warmup_fetcher(symbol, tf_ccxt, limit) -> pd.DataFrame` |
| `order_adapter` | `prepare_order(signal)`, `place_order(signal)`, `find_order(client_order_id, symbol)`, `get_order(order_id, symbol)`, `list_open_orders(symbol)`, `cancel_order(order_id, symbol)`, plus mandatory live reconciliation `get_position(PositionRequest)`; all order results follow the cumulative execution-report contract above |
| `execution_identity` | adapter-observed `ExecutionIdentity`; live-only, compared with the order adapter before checkpoint lookup |
| `state_store` | `load(state_key) -> LiveRuntimeState \| None`; `save(state, orders=())` atomically checkpoints state and upserts changed order facts; `restart_durable` declares whether those writes survive the process, and live requires `True`. The checkpoint leaves out an order's placement `error`, so an upsert that carries none keeps the one already recorded |
| `runtime_revision` | caller-owned opaque code/image identity and the run's code revision; required in live mode and checked against restored state before broker access; a sim whose checkpoint names another revision starts a new run that continues the checkpoint's account and halt |
| `halt_file` | path of the file a live halt is written to before it acts, and a `request_halt()` before it returns, in a writable directory that outlives the process; required in live mode, refused in sim. A start finding a halt there that its checkpoint lacks starts halted, and only `reset_halt()` removes it ([engine usage](../guides/engine-usage/execution-and-risk.md#execution-policy-risk-controls-and-portfolio-diagnostics)) |
| `alerts` | an `Alerts` (`librae/live/alerts.py`) wrapping a `Notifier`: an `.enabled: bool` attribute and `send_message(text, *, audience, silent)`, `audience` being `"strategy"` or `"ops"`, called on one background thread in push order (fire-and-forget); `text` is Telegram HTML with values escaped. The engine binds the run's name, account (shown on the ops chat's broker alerts), mode, currency, clock and halt state to it; the same instance may be shared with sinks built before the trader, as the reference factory does. Without one, events are only logged |

All integrations default to `None` in direct `LiveTrader` construction except
the required market-data adapter. Live mode rejects construction without an
order adapter and durable state store. The orchestration factory is the only
place that selects the repository's built-in implementations.

## parse_with_config (CLI + YAML merging)

`build_run` uses this set of functions to merge CLI args with config.yaml.
Nested blocks like `telegram` are automatically split off as a dict, bypassing argparse.

```python
from librae.orchestration.cli import base_parser, parse_with_config, setup_logging

p = base_parser("My strategy")
args = parse_with_config(p, config_path=Path(__file__).parent / "config.yaml")
# args.mode, args.dry_run      ← runtime flags (argparse)
# args.strategy                ← dict from config.yaml's strategy: block
# args.telegram                ← dict from config.yaml's telegram: block
```

## run_strategy (one strategy definition for every mode)

A strategy's `run.py` declares the strategy once and hands it to
`run_strategy`, which builds the run with `build_run` and runs the mode the
command line selects:

```python
from librae.orchestration.cli import StrategyParts, StrategySpec, run_strategy


def build(config):
    params = config.params or {}
    return StrategyParts(strategy=MyStrategy(), features=partial(prepare, **params))


SPEC = StrategySpec(build=build, history=my_history_source)

if __name__ == "__main__":
    run_strategy("my_strategy", __file__, SPEC)
```

- `build(config)` returns the strategy and exactly one feature callback,
  `features` (per symbol) or `batch_features` (cross-asset); it is the one
  place `config.params` is read, so every mode runs the same parameters.
- `history` is a `librae.integrations.HistorySource`: the caller's bars for
  one subscription, from `ExecutionPolicy.history_periods` bars before
  `config.start` through `config.end`, with funding and borrow already
  attached. Without it the strategy runs only in sim and live. A run whose
  history has no bar of a symbol in the window is refused.
- A backtest needs `--start` and `--end` (or `start`/`end`/`periods` in
  `strategy.params`). It is skipped when a run is saved under the same
  configuration and `--backtest-revision`, unless `--force`. It then runs
  `Backtest` with the feature callback, so each bar's features come from the
  window sim reads
  ([feature callbacks](../guides/external-data.md#broker-ohlcv-outside-the-engine)),
  prints the metrics and, unless `--no-db`, saves the result, its signals and
  its bars from `start` on, the run `trade.sh backtest` verifies.
- Sim and live go through `build_live_trader`, with the spec's
  `adapter_factories` and the `data_adapter_overrides` it builds from the
  config.

`examples/simple_sma/run.py` is a complete runner. A research script that
needs another assembly uses `build_run` and `Backtest` directly.
([decision](../decisions/2026-12-14-one-strategy-spec-for-every-mode.md))
