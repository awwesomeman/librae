# Architecture & Naming Conventions

> **Purpose**: this is the living current-state architecture. Historical
> rationale stays in `docs/decisions/`.
>
> **Scope**: engine layering, the DB access layer, and naming conventions.
> The optional monitoring console, Docker, and VM operations are documented in
> `docs/guides/optional-infrastructure.md`. Usage examples and runtime
> behavior are documented in `docs/guides/engine-usage.md`.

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
  ([Broker Adapter Design](#broker-adapter-design-libraebrokers)), and
  [Broker API compatibility](#broker-api-compatibility)'s response-shape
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
within the optional package. Strategy names group runs without combining their
results. Signal analysis has its own selection and entry point; it does not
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

Static integration contracts live in `librae.integrations`; the offline
feature look-ahead check lives in `librae.testing`. Reference
implementations live in the regular `librae.brokers`, `librae.db`,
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

## Data acquisition and ownership boundary

| Mode | Supplied by | Librae does | Librae does not |
|---|---|---|---|
| Backtest | Caller-prepared DataFrame | Validate OHLCV/features and run deterministic events | Read TimescaleDB or call a broker/vendor API |
| Sim | Injected `LiveTrader.adapter` or orchestration factory | Poll completed-bar snapshots and retain a rolling history | Subscribe to streaming ticks or ingest third-party factors |
| Live | Same as sim | Poll bars, submit orders, and require durable runtime state | Treat analytics storage as execution state |

The engine's default sim/live warm-up calls its injected adapter directly.
DB-first history plus API gap filling is a caller-owned policy injected through
`warmup_fetcher`; it is not a hidden engine fallback. The repository's
`librae.orchestration.live.build_live_trader()` factory supplies the built-in broker,
TimescaleDB, and Telegram integrations and accepts explicit third-party
adapter factories, notifier, and state store instances. Direct `LiveTrader`
construction never imports reference integrations. Sim may run in memory,
while live always requires an explicitly injected durable `state_store`. The
store must declare `restart_durable = True`; the persistence methods alone are
satisfied by a dictionary, so live fails closed on a store that declares
nothing rather than reaching order-capable startup with no recovery state.
Live also requires a local `halt_file`: a halt made while the store is down
reaches the checkpoint only once the store answers, and the file keeps a
restart in between halted.

The bars a run saw are evidence of that run, not market data, and the engine
never reads them back to decide. Sim and live store in `run_bars`, keyed by
run and with when the engine received each version: for each symbol a
decision advances, its primary-subscription bar and the part of the window
behind it that no earlier decision of that symbol read; every later version
of a bar already decided; and, after a restart, the window the last decision
before it read, as re-read. Auxiliary subscriptions are not stored, and the
bars a batch feature reads for a symbol the event does not advance are stored
only once a decision of that symbol reads them. A backtest
records the exact subscriptions and range it used in `backtest_runs`; it
copies its input bars only when saved with `store_bars=True`, for charts.
Collected market data belongs to the caller, which owns its store, its
revisions and how it names instruments. A run's `symbol` is the engine's alias
for the instrument within that run, which the caller maps to its own naming;
it is never a market-data key.

Database-backed backtest reuse is opt-in. `config_hash` identifies resolved
engine configuration only; it does not identify caller-owned strategy code or
input data. A caller that wants cache reuse supplies one immutable
`backtest_revision` covering both, and persistence derives a separate
`backtest_cache_key` from that revision and `config_hash`. Without a revision,
the backtest executes and persists as a new run; this is a first-class
no-cache mode, not a legacy compatibility path. Librae does not inspect Git or
hash caller data implicitly.

Live checkpoint compatibility follows the same ownership boundary but uses a
separate `runtime_revision`. It is an opaque identity supplied by the caller's
orchestration and is not part of `RunConfig` or `config_hash`. Live mode
requires it, persists it in the checkpoint, and rejects a missing or different
identity before broker reconciliation or order work. The engine does not
inspect Git, package metadata, or container images to derive it.

Live mode also requires the selected order adapter to report a sanitized
`ExecutionIdentity` before checkpoint lookup or run registration. Broker,
paper/sandbox/production class, endpoint/venue label, and an opaque hash of
the authenticated account form this identity; credentials and raw account IDs
never enter logs or persistence. The live state key is
`live:<config_hash>:<execution-identity-digest>`, so coincidentally flat paper
and production accounts cannot resolve the same checkpoint. Account ownership
leases use the observed broker identity rather than the caller's display
`account_id`.

`Backtest` does not infer column names, timestamps, symbols, or data-source
semantics: callers pass the canonical `(symbol, datetime)` UTC index.

`timeframe` defines the completed strategy bar and data-event clock.
`poll_seconds` independently defines the runtime loop cadence: each cycle may
refresh active orders, run due reconciliation/heartbeat work, and check the
completed-bar endpoint. Sim/live makes it explicit and warns when it is slower
than one bar. A faster poll does not create a strategy event or an intrabar
PnL/risk mark; only a newly completed bar does. Streaming market-data
subscriptions and an independent quote-driven risk clock are not implemented.
Third-party data is joined point-in-time by the caller and returned as extra
columns from the same adapter snapshot; see
[External market data and factors](docs/guides/external-data.md).

Events follow the bars' availability. When the primaries share one bar grid
(`bar_grids_align`, read from the calendars' session boundaries rather than
their names: intraday, every segment opens at one phase of the period's grid;
a day, week or month bar never starts while another symbol's is open), bar
starts already order the bars by completion, and every mode runs one event per
bar start, keyed by it. Off one grid a later-starting bar can complete first,
so every mode runs one event per instant at which primary bars become
available:

- The event is keyed by that instant: the `ts` of its equity and snapshot
  rows, of its `Context` and of the checkpoint's last decided event, which is
  then not a bar start. Calendar logic keyed on bar starts reads each bar's
  own start from `Context.market_data`, which such a run always carries;
  signals keep their bar's start. A bar counts as available no earlier than
  its symbol's previous bar, so a late bar holds only its own symbol, and a
  warning names the symbols it delayed.
- Each leg fills on its own bar, so `PortfolioWeights` and `group_id` orders,
  which execute on one event, are refused when their legs' bars are not in
  the deciding event. At the end of a backtest each position closes on its
  own last bar.

Within those events:

- A bar's `available_at` is when it is safe to observe. An adapter that holds a
  bar ending its trading segment for `SEGMENT_END_SETTLE` stamps the settle
  into it (`settled_available_at`), so that bar is available, and decided, a
  settle after another grid's bar of the same start.
- A decision is made when its event's bars are all available, the latest
  `available_at` seen so far. A backtest or sim fills its intents, and a
  drawdown or margin-call exit it queues, on each symbol's first bar that
  starts at or after that instant; sim checkpoints the instant with each. Live sends its orders
  when it decides, and an intent for a symbol without a bar in the event when
  that symbol's next bar is decided.
- Sim/live decide an event once with each required symbol whose next bar is
  available by the event's availability: by the `available_at` its source
  declares (`market_data_available_at`), else its completion floor. A shut
  market or a later publication does not hold the rest. The event waits
  `LiveTrader.COHORT_HOLD` for such a bar's arrival jitter; a bar arriving
  later is decided at its own start, or off one grid its own availability,
  when it arrives, ordered by its symbol's watermark alone. On one grid,
  sim decides that start again with its bars already decided, the new
  decision replacing what the earlier one left pending and seeing each held
  position's bar count as the first did, until a later bar executes and so
  acts on the earlier decision. After that the bar is
  decided without them, reading every symbol only through its start, as of
  its own availability, so its fills do not wait for the later bars.
  A start decided again rewrites its equity point, its return still taken
  over the point before it and its turnover counting every fill since then.
  A bar decided once a later event is committed, a later bar has executed
  or a later point is written writes no point: its start keeps the point written then, if any, and its
  fills are valued at the next point. A backtest has a point at every
  start, so a start where only the late symbol had a bar has none in sim.
- Known gap: where one symbol's segment-ending bar carries the settle, live
  decides the others at their own availability without it and that bar in a
  later event, while a backtest decides them together at the settled
  availability and fills the others later. With 24/7 and XTAIFEX at M5, an
  intent on the 05:40 bars fills the 24/7 symbol at 05:50 in a backtest when
  the TAIFEX bar carries the settle, and at 05:45 when it carries only its
  completion floor.

Runtime health follows that polling contract rather than the strategy bar
timeframe. `poll_seconds` is persisted with run metadata, and a heartbeat is
stale after three missed poll cycles. The standalone watchdog and the console
consume the same multiplier.

## Broker Adapter Design (`librae/brokers/`)

- One flat adapter class per observed broker-product protocol
  (`ShioajiAdapter`, `CryptoAdapter`, `IBKRAdapter`), **duck-typed, no shared
  ABC**. A genuinely separate product API may have a focused adapter:
  `BinanceStocksAdapter` exposes only its currently implemented catalog/quote
  capabilities and is not presented as an OHLCV/order adapter. Market/account
  signatures include `fetch_ohlcv` and `info`; the public live
  `OrderAdapter` contract includes `get_position(PositionRequest)` plus
  `prepare_order`, `place_order`, `find_order`, `get_order`,
  `list_open_orders`, `cancel_order`, and the pre-start
  `execution_identity()` capability. An adapter may also expose
  `verify_venue_setup(instruments)`, which a live run calls right after
  resolving the identity and before restoring state; it raises to refuse the
  start. An adapter without it, and every simulated run, starts unchecked.
- `data_source` and `data_adapter` describe where bars come from; `broker` describes where orders go. Live execution never infers a broker from a symbol, market, or data source. Supply `RunConfig.broker`, compatible per-symbol `instrument_overrides[symbol]["broker"]` values, or an injected `order_adapter`; an unresolved or incompatible route fails before adapters are constructed. An explicitly selected broker may reuse the same adapter session as market data.
- Cross-broker behavior is generalized only at an observed engine boundary. `LiveExecutor` builds one broker-neutral `PositionRequest` from the configured canonical/venue identity, currency, security type, exchange, `contract_month`/`continuous_alias`, and `CostModel.multiplier`; every adapter accepts that request and returns the same position shape. Contract lookup, broker-native symbol syntax, CCXT balance conventions, Shioaji direction enums, and IBKR `conId`/`avgCost` handling stay inside the concrete adapter. Add a shared field or helper only when more than one real adapter needs the same semantic; do not create broker hierarchies or speculative capability abstractions.
- `prepare_order` runs before durable queueing and network I/O. It applies CCXT precision plus amount/price/notional limits, Shioaji whole-lot and price-limit rules, or IBKR `ContractDetails` size increments/minimums. A quantity that rounds below the venue minimum fails; it is never silently submitted as zero. That size refusal (below the minimum amount, notional, or whole lot, or rounding to zero) raises `OrderBelowVenueMinimumError` (a `ValueError` from `librae.integrations`), so the engine can skip an ungrouped exit the venue will never accept instead of halting; every other preparation failure, including a maximum or a price outside the venue's band, stays a plain `ValueError`. A prepared limit price may not differ from the strategy's validated limit. Fixed `price_increment` metadata is authoritative when present; price-band rules remain adapter/venue-owned rather than treating a cost-model tick or IBKR's minimum possible tick as a universal grid.
- `place_order` is an order/execution-report boundary, not a boolean acknowledgement. `LiveExecutor` normalizes submitted, accepted, partial, `cancel_pending`, filled, cancelled, and rejected states. A filled response must provide order id, requested/filled quantity, average execution price, broker execution timestamp, and explicit cash-currency fee/commission (zero is valid). A non-flat position snapshot must provide finite side/quantity and a positive average price; missing fields never mean flat or zero. A position snapshot must never be used to invent the missing fill price, fee, or timestamp.
- Reconciliation reads (`get_position`, `list_open_orders`, `get_balance`) and order status reads (`get_order`, `find_order`) raise `BrokerUnavailableError` (from `librae.integrations`, chained from the SDK error) only for failures the adapter knows are transient: the venue gave no answer and the read had no effect. Everything else, including authentication and permission errors, propagates unchanged and fails closed, so an adapter that cannot tell the two apart classifies nothing. `CryptoAdapter` maps ccxt's `NetworkError` family except `InvalidNonce`, a client-side fault the venue answered; ccxt files some refusals no retry clears in that family too (Binance's `-2015` once a session has authenticated, an unparsed 4xx reply), which only the engine's time bound ends. `IBKRAdapter` raises it when its client is not connected, because ib_async empties its position, trade and account caches once it processes a socket drop (ib_async 2.1.0 `Client._onSocketDisconnected` calls `Wrapper.connectionClosed`, which resets them), and they would then read as a flat book; nothing in Librae reconnects that client, so a drop halts at the engine's bound and needs a process restart. Its status reads look in the trade cache first and, finding it empty on a dropped session, fall back to the completed-order lookup, which ib_async refuses with `ConnectionError("Not connected")`, so they raise it there. A drop ib_async has not processed yet, because its event loop has not run since, still serves the old caches and reports the client connected; nothing detects that window. `ShioajiAdapter` maps the SDK's connection, timeout and maintenance errors (`ShioajiConnectionError`, `ShioajiTimeoutError`, `SystemMaintenance`, per the shioaji 1.7.0 type stub; which one a network blip raises is unverified live). How the engine tolerates the type is in [engine-usage.md](docs/guides/engine-usage.md#reconciliation-live-only) and its persistent poll errors. Order placement and cancellation are outside this contract: a cancel's own read after the cancel went out keeps its SDK error, and only a cancel that sent nothing may raise the type, as `IBKRAdapter.cancel_order` does by reading an order that is no longer open instead.
- `place_order` raises `OrderRejectedError` (from `librae.integrations`, chained from the SDK error) only for a refusal the adapter knows left no order at the venue, with `account_fault=True` when the account rather than the order was refused (credentials, permissions, clock). Everything else propagates unchanged and is an unknown outcome. `CryptoAdapter` raises it for any failure before `create_order`, since nothing has been sent (missing credentials is an account fault), and for `create_order` failures only by exact ccxt type against the allowlist in `crypto_adapter.py`, so a class ccxt adds later stays unknown. That allowlist is verified offline for Binance error bodies only; its source and the single-request assumption are recorded beside it. The IBKR and Shioaji adapters classify nothing: both SDKs return a trade object from placement, and which of their exceptions would mean a definite refusal is unverified; a refusal they report as an order status already takes the rejected path. What the engine does with each outcome is in [engine-usage.md](docs/guides/engine-usage.md#related-multi-leg-order-contract).
- CCXT's unified order shape is normalized directly; base-currency fees are converted at the reported average price, while an unrelated fee currency fails closed. Shioaji and IBKR may initially return only an acknowledgement, so their adapters retain/query the broker trade object and enrich cumulative fills from deals/fills. If execution time or explicit commission is not yet available, the report remains invalid and no local fill is invented from order price or `CostModel`.
- `librae/brokers/base.py` only provides pieces that are genuinely shared and byte-for-byte identical: static metadata, credential loading, completed-bar filtering, and canonical order validation/rounding. `CredentialConfig.from_env(prefix)` uses `{PREFIX}_{FIELD}` (e.g. `SHIOAJI_API_KEY`, `BINANCE_API_KEY`). `CryptoAdapter`/`CryptoCredentials` are exchange-agnostic (they pick a CCXT backend via `exchange_id`); only Binance is wired up today, using `BINANCE_*` as the prefix — adding a second crypto exchange means reusing the same class with a different prefix (e.g. `OKX_*`), no changes to the shared logic needed.
- OHLCV returns a uniform schema: `[ts, open, high, low, close, volume]`, with `ts` as the UTC-aware bar-start datetime and `volume` NaN where the source reports none ([data contract](docs/guides/engine-usage.md#backtest-data-contract)); timeframe-string conversion is shared via `librae/core/utils.py` (`interval_to_timedelta` etc.), not reimplemented per adapter.
- Where a type constraint is needed, use `typing.Protocol`, **declared minimally
  at the call site** rather than a hierarchy covering unrelated capabilities.
  Third-party packages import the stable façade in `librae.integrations`;
  optional balance reads, for cash reconciliation and the free-balance check
  before an entry, are a separate `BalanceReader` capability.
- An async-ABC layering was tried once (`MarketDataAdapter`/`OrderAdapter`/`AccountAdapter` plus a `MarketHub` for unified dispatch — see `docs/decisions/2026-03-26-market-adapter-architecture.md`), and removed because Shioaji's auth model (stateful login+CA) and CCXT's (stateless per-call REST) diverge too much, and no adapter ever actually used that layering. **The current state is flat duck-typed classes — don't reintroduce a cross-broker shared hierarchy.**
- Futures have one broker-neutral selection rule, defined once in `validate_futures_selector` and applied both where an instrument is registered and where an adapter resolves a contract: an instrument fetched as a future — a dated monthly/quarterly `instrument_type` — must set exactly one of `contract_month="YYYYMM"` (an exact expiry) or `continuous_alias=True` (a deliberately dynamic contract, whose meaning is the venue's own). `security_type` must name the same product as `instrument_type` (`STK` is `spot`, `FUT` a dated contract), because it picks the venue contract bars and orders use while `instrument_type` drives accounting, shorting and margin; a contradiction is refused when the instrument is resolved rather than reconciled. An override cannot clear a registered `security_type`, so a registered symbol traded as another product needs its own key. `symbol` is the opaque, unique engine/position key and is never parsed; use a readable key such as `ES_202609` when holding multiple expiries. `venue_symbol` is the broker-facing root or native contract code. Adapters translate those common facts into their native representation instead of forcing one broker's symbol grammar on every broker.
- IBKR consumes a product root in `venue_symbol` plus the separate `contract_month`. Shioaji and CCXT may instead require an exact broker-native contract code in `venue_symbol`; they still receive the common month/alias identity, but the adapter does not parse or reconstruct proprietary symbol syntax. This is one semantic interface with broker-specific resolution, not one universal ticker format.
- `IBKRAdapter` covers US stocks and futures. Stocks are SMART-routed by
  symbol; futures require `security_type="FUT"` and an exchange. Exact
  contracts use `contract_month`; only `continuous_alias=True` selects the
  nearest non-expired contract. Reconciliation matches the stable `conId`, and
  `CostModel.multiplier` must match the broker contract multiplier.
- The configured Shioaji engine account route is Taiwan futures.
  `prepare_order` rejects stock (`STK`) contracts outright — stock cash and
  reconciliation semantics are not supported; stock market data remains
  available via `fetch_ohlcv` with a date window. Futures R1/R2 contracts require `continuous_alias=True`;
  exact contracts use a non-alias `venue_symbol` and matching
  `contract_month`. Position reconciliation checks alias and target codes
  through `futopt_account`.
- A live Shioaji poll of a future (`fetch_ohlcv` without dates) is served
  from the session's tick subscription, aggregated into the minutes
  `kbars()` returns. `kbars()` only seeds the minutes before the
  subscription and settles minutes the stream may have missed, since
  Shioaji caps it at 270 queries a session and rules out polling it; a
  minute that may lack trades is not served as complete. The rules and
  their evidence are in `librae/brokers/shioaji_stream.py`. That path is
  verified on TAIFEX futures only: a `fetch_ohlcv` without dates of any other
  contract (stock, index, option) raises `ValueError` rather than poll
  `kbars()`, so those need `start`/`end`; dated fetches read `kbars()`.
  `LiveTrader` polls without dates, so it refuses such a symbol on a
  Shioaji route at construction.
- `CryptoAdapter` keeps the CCXT unified symbol as `venue_symbol`. A delivery future must set `contract_month`, checked against CCXT market `expiry`; spot and perpetual markets cannot carry that field. Binance continuous klines remain a data/research API and are explicitly rejected by order/position paths instead of being mistaken for an orderable contract.
- On a CCXT contract market, `CryptoAdapter` sends every `reduce`/`close` order (including a flip's reduction leg) with CCXT's unified `reduceOnly`, so a stale local book makes the venue refuse the exit instead of opening opposite exposure; spot and `open`/`add` orders never carry it. The derivatives account must be in one-way (net) position mode: the engine holds one net position per instrument and never sends `positionSide`, and Binance USD-M rejects `reduceOnly` in hedge mode while requiring `positionSide` there (source: Binance USD-M Futures REST API, New Order; ccxt `binance.create_order` docstring). `CryptoAdapter.verify_venue_setup` reads the mode through ccxt's `fetch_position_mode` for each configured contract market and refuses hedge mode or no answer; a venue whose ccxt class does not declare `fetchPositionMode` in `has` starts unverified with a warning, even if it implements the method, because that answer's semantics are unverified. The same check refuses a symbol whose declared `instrument_type` (spot versus `contract_*`) disagrees with the CCXT market, because decision preflight follows the declaration while `prepare_order` follows the market. It also reads each contract's margin mode (`fetch_margin_mode`) and refuses anything but cross margin, the one account the engine margins, and reads each rate-basis contract's leverage (`fetch_leverage`): a configured `leverage` must match it, and without one the venue's initial rate may not exceed the instrument's, or the venue would refuse entries the engine admits; a venue that declares neither method starts unverified with a warning. For a contract declared with notional brackets it reads the venue's (`fetch_leverage_tiers`) and refuses a declaration looser anywhere up to the cap the run's leverage allows (lower maintenance at some notional, a higher cap, a higher `max_leverage`), since the engine would admit or keep positions the venue refuses or liquidates; a stricter one starts with a warning. Without a configured `leverage`, the venue's own leverage must also allow the engine's cap, because a higher leverage reaches fewer brackets. Tiers whose floors, caps or maximum leverage do not form such a table refuse the start. Only Binance's linear contracts are compared: ccxt 4.5.66 fills the unified tier fields with notional only there (`binance.parse_market_leverage_tiers`; a COIN-M tier carries quantity, `okx.parse_market_leverage_tiers` contract sizes), so any other contract, or a class that reports no tiers, starts unverified with a warning ([decision](docs/decisions/2026-12-05-account-level-margin.md#amendment-2026-12-06-notional-brackets)).

### Broker symbol discovery

`BinanceStocksAdapter.available_symbols()` and `IBKRAdapter.available_symbols()`
query the broker's current catalog; they do not copy thousands of changeable
venue symbols into the built-in registry. They return immutable
`AvailableSymbol` values with a suggested canonical key, the adapter-facing and
native symbols, instrument/asset class, expiry, current contract rank, and
verified multiplier/tick metadata when the venue supplies them. Query matching
is exact against broker id, unified symbol, base, or base+quote so `query="MU"`
cannot silently select `MUU`.

- Binance Stocks is a separate `/sapi/v1/equity/*` product: discovery uses its
  API-key-authenticated `exchangeInfo` catalog and plain tickers such as
  `MU`/`GOOGL` (the website's `EQ_GOOGL` is a page route, not the API symbol).
  Its current REST API exposes latest quotes but no historical OHLCV, so
  discovery does not fabricate a built-in `RunConfig` bar route.
- IBKR discovery uses the connected read-only TWS/Gateway session's
  `reqContractDetails`. Futures require an exchange.

`contract_rank=0/1` identifies the current nearest/next listed exact contract
in that catalog snapshot. Selecting such a dated result pins its
`contract_month`; it does not roll later. A venue-native R1/R2 result has
`continuous_alias=True` and may change its target. This distinction prevents a
discovery convenience from silently changing live exposure. Backtests have no
roll ledger, so they refuse a continuous-series position held through a
contract switch rather than booking the gap between contracts: where the bars
name their contract, the switch is where it changes; a registered TAIFEX
alias read from its own source switches in its final settlement session; any
other continuous series without contracts is refused (see the
[backtest data contract](docs/guides/engine-usage.md#backtest-data-contract)).

For a `RunConfig`, use `candidate.canonical_symbol`,
`candidate.instrument_override()`, and `candidate.cost_override()` to build the
two existing per-symbol maps programmatically; `instrument_override()` names no
`data_source`, so a run mixing sources adds it. Discovery never guesses
commission, tax, margin policy, account, or trading calendar.

### Broker API compatibility

Broker integration compatibility has two independently maintained boundaries:

- `pyproject.toml` declares the tested SDK API family with both lower and upper
  bounds (`ccxt`, `shioaji`, `ib-async`); `uv.lock` pins the exact repository
  development/deployment versions. SDK contract tests construct and call the
  concrete SDK surfaces Librae depends on. An SDK range update is therefore an
  explicit compatibility change with tests, not an incidental install-time
  upgrade.
- Broker-hosted REST/socket API versions are not Python packages and do not
  belong in TOML. Versioned endpoint paths and adapter parsers are maintained
  in code. For example, Binance Stocks records official schema `1.0.0` and
  calls `/sapi/v1/equity/*`; broker changelogs plus integration/contract tests
  govern upgrades. If a broker provides no version negotiation, Librae must
  fail on an incompatible response shape rather than silently reinterpret it.

Librae owns compatibility of its adapters with the declared SDK and broker API
contracts. Users own credentials, account permissions, jurisdiction/product
eligibility, broker-side enablement, and upgrades made outside the lockfile.

## Engine design (`librae/`)

### Layout

```
librae/
├── core/                     shared domain model (pure computation, no I/O)
│   ├── strategy.py           Strategy, OrderIntent, PortfolioWeights, Context, Position, PositionState, Fill
│   ├── executor.py           simulated matching plus apply_execution_fill for externally confirmed fills
│   ├── cost_model.py         CostModel (commission / slippage / tax / contract multiplier / margin)
│   ├── margin.py             account margin: available margin, margin-call sizing, bankruptcy
│   ├── metrics.py            performance metrics + on-demand trade/signal outcome analysis
│   ├── run_config.py         RunConfig + ExecutionPolicy + RiskPolicy — typed run parameters
│   ├── resting_orders.py     resting intent lifetime — day expiry and cancel/replace, for backtest and sim alike
│   └── utils.py              generate_run_id, infer_timeframe, to_ccxt, to_canonical
│
├── integrations.py           stable public protocols and broker value types
├── testing.py                offline feature-causality check
│
├── backtest/                 backtest runtime
│   ├── engine.py             Backtest — bar-by-bar execution + optional position snapshots + build_output()
│   ├── result.py             raw side-effect-free backtest result models
│   └── schema.py             BacktestOutput, RunMetadata, StrategyMetrics, PositionEventRecord, PositionSnapshotPoint
│
├── live/                     real-time / sim runtime
│   ├── engine.py             LiveTrader — data-driven multi-symbol polling events
│   ├── executor.py           OrderRequest/ExecutionReport + LiveExecutor normalization
│   ├── state.py              restart checkpoint types + LiveStateStore protocol
│   ├── data_readiness.py     primary-input staleness + absent-input reports (edge-triggered)
│   ├── auxiliary_cache.py    auxiliary refetch cadence + freshness that never holds the run
│   ├── ohlcv_audit.py        best-effort vs at-least-once OHLCV audit delivery + its queue
│   ├── halt_recovery.py      whether a halted run may reset, and the blocking reason
│   ├── halt_file.py          a live halt kept on local disk until reset, for restarts the store missed
│   └── persistent_alerts.py  alerts for a lasting problem — first, repeat, resolved
│
├── console/                  read-only Streamlit monitoring console (`console` extra)
│
└── config/                   configuration management
    ├── market_config.py      MarketConfig dataclass + built-in market registry (costs, tick size, spot short-sale margin)
    ├── symbols.py            SymbolInfo/ProductInfo + built-in registries (symbol → product, market, data_source, multiplier, margin)
    └── taifex_margin.py      TAIFEX per-contract margin schedule of TX/MTX/TMF, one row per revision with its notice
```

`librae/core/trading_calendar.py` owns session labels and session-aligned
resampling; `librae/core/liquidity.py` owns lagged completed-session ADV.
Sessions come from `exchange_calendars`; the hours of XTAI and the TAIFEX
calendars come from `_SESSION_HOURS` in that module, rows of segment hours by
the date they took effect, each citing the exchange's record of the change. A
segment keeps the hours in force on the day it opens, so a TAIFEX session has
a night segment only once the venue ran one; a night the venue cancelled while
its session traded is a row in `_CANCELLED_NIGHTS`. Where TWSE or TAIFEX departs
from those sessions, a row in `_XTAI_OVERRIDES` in that module closes a day or
opens one (a weekend day included) for XTAI and the TAIFEX calendars, which
trade its sessions. A row
cites the exchange's announcement or the daily record that shows the day.
Report it upstream, and delete it once a release includes it; a test fails
until then.
Neither belongs in a broker adapter or strategy. `librae/config/symbols.py`
owns each instrument's `calendar_id`. Package dependencies follow
[Product position and system boundaries](#product-position-and-system-boundaries).

`SIFMA_US`, the US bond market's trading days, has no exchange_calendars
counterpart: `_SIFMA_US_RULES` holds the holidays SIFMA recommends a full
close on, and a row in `_SIFMA_US_OVERRIDES` closes or opens a day against
them, citing the recommendation.

### Execution flow (strategy → engine → output)

This is a different thing from the "Data flow" section below: that one is about the read/write pipeline between DB tables; this one is the call sequence within a single run, from strategy code to the final result.

```
Strategy ETL (utils.py)  →  DataFrame (MultiIndex + signal columns)
                              ↓
Strategy logic (strategy.py)  →  on_bar(ctx) → list[OrderIntent] (optionally group_id-tagged) | PortfolioWeights
                              ↓
Engine (engine.py)     →  execute_order_intents / execute_portfolio_weights
                              ↓
Output (build_output)  →  BacktestOutput (metrics + equity/position/allocation facts + events)
```

The lifecycle terminology and breaking migration are recorded in
[`2026-07-28-strategy-decision-execution-naming.md`](docs/decisions/2026-07-28-strategy-decision-execution-naming.md).
Run configuration, metadata, and shared-type SSOT decisions are recorded in
[`2026-07-28-run-contract-ssot.md`](docs/decisions/2026-07-28-run-contract-ssot.md).

### Usage

Concrete usage examples and runtime behavior (backtest/live call patterns,
execution policy, risk controls, funding, reconciliation, staleness
detection, monitoring) moved to
[`docs/guides/engine-usage.md`](docs/guides/engine-usage.md) to keep this
document scoped to layering, boundaries, and naming conventions.

### Core types

#### Strategy layer

| Type | Description |
|------|------|
| `Strategy` | abstract base class, implements `on_bar(ctx) -> list[OrderIntent] \| PortfolioWeights` |
| `Context` | immutable event snapshot: current bars, positions, one account snapshot, callback period index, and the continuous series to exit before their next contract switch |
| `StrategyDecision` | return type: `list[OrderIntent] \| PortfolioWeights`; `[]` means no decision; one intent per symbol, except a `[close, opposite-side entry]` reversal ([engine guide](docs/guides/engine-usage.md#reversing-a-position)) |
| `PositionSide` / `OrderAction` / `PositionEventType` | canonical literals reused by strategy, execution, live, and persistence schemas |
| `OrderIntent` | symbol-level instruction: `action` = long / short / close; `group_id` identifies related legs — backtest/sim stage them as one local fill-or-kill unit, while live preflights them before serial broker submission and does not claim venue atomicity (see the [related multi-leg contract](docs/guides/engine-usage.md#related-multi-leg-order-contract)); `time_in_force` (`day`/`gtc`/`ioc`/`fok`) sets the order lifetime — backtest/sim model it from bar data (eligible-event count plus whether a short fill counts, measured against the engine's own participation limits, never book depth), while live delegates the real lifetime to the broker |
| `PortfolioWeights` | timestamped portfolio weights: next-bar resolution in backtest (optionally bounded whole-book deferral on explicit untradability), next-cycle simulation resolution, immediate market-order sizing in live |
| `Position` | frozen position (what the strategy sees): symbol, side, entry_price, quantity, unrealized_pnl |
| `PositionState` | mutable position (engine-internal): tracks periods_held, entry_commission, entry_slippage, entry_tax, total_entry_cost |

#### Execution layer

| Type | Description |
|------|------|
| `Fill` | fill report: price, quantity, commission, slippage, tax |
| `OrderRequest` | live broker request: client id, canonical + venue symbol, side/quantity, position effect, market or limit, submission time, time_in_force (resolved to `ioc`/`day` by order type when unset), and the decision reference price that implementation shortfall is measured against |
| `PositionRequest` | broker-neutral live reconciliation identity: canonical + venue symbol, currency, multiplier, and concrete routing fields |
| `ExecutionReport` | normalized live state: submitted/accepted/partial/cancel_pending/filled/cancelled/rejected plus confirmed execution facts, or a placement refusal's reason; no slippage cost, since the fill price already embeds it |
| `TradeResult` | completed trade: full entry/exit info + PnL + periods_held |
| `TradePnL` | PnL breakdown: gross_pnl, net_pnl, commission, slippage, tax |
| `CostModel` | cost model (frozen): multiplier, commission (commission_per_contract × qty + commission_rate × notional, floored at min_commission per trade), slippage_ticks, tick_size, tax, volume_impact_ticks (extra ticks at 100% bar participation, default 0 = off); costs only, no margin |
| `MarginSpec` | an instrument's margin (frozen, `librae/core/margin.py`): basis (`rate` of mark notional or `per_contract` amount), `MarginTerms` (initial, maintenance) by `effective_at`, and for the rate basis optional notional brackets (`MarginBracket`: cap, max leverage, maintenance rate and amount); see [Account margin](docs/guides/engine-usage.md#account-margin) |
| `ExecutionPolicy` | run-wide default fill field, liquidity caps, validated warmup retention, and optional local live-order timeout |
| `RiskPolicy` | optional engine-level position, exposure, drawdown, order-notional, and live limit-price controls |
| `RuntimePolicy` | sim/live polling cadence, reconciliation cadence, and market-data worker count; excluded from execution identity |

#### Output layer

| Type | Description |
|------|------|
| `BacktestOutput` | run metadata, one account's performance, currency-labelled order events, and optional position/allocation snapshots |
| `TabularArtifact` | versioned manifest plus logical DataFrames for caller-selected local serialization |
| `AccountPerformance` | one account's currency, initial cash, final equity, net PnL, equity curve, and metrics |
| `RunMetadata` | run_id, strategy, symbols, timeframe, mode, data source, and start/end/run timestamps |
| `StrategyMetrics` | generic period-return, trade, risk, cost, turnover, exposure, and concentration metrics |
| `PositionEventRecord` | position lifecycle event (open/add/reduce/close); commission/slippage/tax belong only to that execution, while close/reduce records also persist their prorated entry costs for exact KPI refresh |
| `EquityCurvePoint` | per-event equity, return, drawdown, gross/net exposure, concentration, and turnover |
| `PositionSnapshotPoint` | per-bar position quantity, signed market value, and realized weight |
| `AllocationSnapshotPoint` | per-event target weight, achieved weight, and drift for one symbol |

#### Shared functions

| Function | Description |
|------|------|
| `simulate_fill(intent, price, available_margin, cost_model, initial_per_unit=...)` | build a deterministic simulated fill; an unsized intent is sized to available margin at `initial_per_unit` |
| `calc_equity(cash, positions, ...)` | calculate mark-to-market equity and the immutable strategy snapshot |
| `execute_order_intents(intents, ...)` | deterministic simulated intent matching; also reused on a copy for live request sizing |
| `execute_portfolio_weights(targets, ...)` | deterministic weight sizing and reduce-then-add planning |
| `apply_execution_fill(...)` | apply an externally confirmed price/quantity/cost/timestamp without re-simulating it |
| `close_position(pos, exit_price, cost_model, spot=...)` | close-out PnL + wallet-balance proceeds |
| `available_metrics(kind=...)` | list supported summary or series metric names without computing them |
| `summarize_performance(period_returns, ...)` | selectable full-sample metrics over caller-aligned return columns; no annualization |
| `compute_performance_series(period_returns, ...)` | selectable return, wealth, cumulative-return, and drawdown paths |
| `queue_market_exit_all(positions, reason=...)` | queues completed-bar risk decisions for the next observed open |
| `liquidate_all(positions, bars, ts, ...)` | liquidity-aware terminal close under the documented end-of-run convention |
| `scale_into_position(pos, fill, cost_model)` | add to a position in the same direction (weighted-average entry) |
| `reduce_position(pos, closed_qty)` | pro-rate position state after a partial close |
| `calc_trade_pnl(...)` | single-trade PnL breakdown |
| `closed_trades(position_events, financing_cash_flows)` | the closed trades `StrategyMetrics` counts, with their costs and financing, as a DataFrame |
| `compute_all(equity_values, timestamps, trades, ...)` | dependency-light performance calculation |
| `side_multiplier(side)` | `"long"` → +1.0, `"short"` → -1.0 |

### Design decisions

- **Primitive signature**: `compute_all()` accepts `Sequence[float]` / `Sequence[datetime]` rather than depending on `BacktestResult`, so the live engine can call it directly too.
- **One closed-trade list**: the backtest summary, `refresh_performance()` and the console all count trades through `closed_trades()`, built from stored position events and financing payments, so the in-memory and refreshed `strategy_performance` cannot drift apart. It is derived on demand; no trade table is kept.
- **Optional integrations, caller-owned reporting**: core metrics use NumPy;
  exchange calendars, CLI YAML, DB, broker, and notification dependencies are
  loaded only by their opt-in features. `librae/core/metrics.py` computes
  (DataFrames/primitives, no chart dependency); charting and HTML reports on
  top of that are not a librae feature. See `examples/trade_report.py` for the
  caller-owned pattern and
  [Product position and system boundaries](#product-position-and-system-boundaries).
- **PositionState in core**: backtest and live share the same mutable position type, tracking `total_entry_cost` to avoid float drift when scaling.
- **Pre-computed bars**: `_precompute_bars()` converts the DataFrame to a dict-of-dicts once up front, avoiding a per-bar `to_dict()` call in the hot loop.
- **Immutable engine output**: frozen result dataclasses use tuple collections in engine-produced `BacktestOutput`; `Context` and `PortfolioWeights.weights` expose read-only mappings. Mutable `PositionState` remains internal.
- **Cash is the wallet balance** (`cash_notional` in `librae/core/executor.py`): spot exchanges its notional with cash (buying pays it, selling or a short sale receives it); a contract moves only costs, realized PnL on reduce or close, and financing. Equity is cash plus each spot position's signed market value and each contract's unrealized PnL, so `calc_equity` takes each instrument's kind (`is_spot`) beside its cost model. Margin never moves through cash: it is a requirement on equity.
- **Account-level margin** ([decision](docs/decisions/2026-12-05-account-level-margin.md)): a run is one account whose positions share one margin pool. `librae/core/margin.py` values equity, initial and maintenance margin at one set of marks and one time; backtest, sim and live planning share it. A fully paid spot long requires its market value; every other position its instrument's `MarginSpec` terms in force at that time: TAIFEX's per-contract schedule for TX/MTX/TMF, a declared spec for any other contract, the market's short-sale terms for a spot short. The instrument owns its margin: a run may not replace a registered spec or set margin through cost overrides, and its one choice is a rate-basis contract's `leverage`, which only raises the initial rate; under the venue's notional brackets, a position's maintenance follows its notional's bracket and the leverage caps the notional an entry may reach. A run with a bar before a spec's first terms is refused. An entry is admitted only when its initial margin and costs fit in `available_margin` (equity less initial margin, or less maintenance margin when a position grown past its bracket cap makes that larger) at the execution marks; closes are never blocked. In backtest and sim, an equity point below maintenance queues `liquidation` reductions that bring available margin back to zero after exit costs (margin positions first, worst unrealized PnL first; spot is sold only for the cash left short) and puts the account in margin call: only engine-owned exits run and decisions are skipped as `margin_call` until the reductions fill and equity covers maintenance again. An equity point at or below zero closes every position and halts the account as bankrupt. Live leaves margin calls to the broker, whose liquidation surfaces as a reconciliation mismatch.

### Config API

> For installation extras and environment-loading behavior, see [Getting started](docs/getting-started.md). This section is the internal code-level Config API.

#### Engine configuration and repository options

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

#### MarketConfig (market costs)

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

#### Per-symbol overrides (`RunConfig.symbol_cost_overrides`)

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
contracts share: market, instrument type, currency, calendar, multiplier,
tick and quantity rules, margin, and the per-contract fee (`ProductInfo` in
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
  symbols: [MU]
  account:
    account_id: ibkr_main
    currency: USD
    initial_cash: 100000
  market: us_equity
  data_source: ibkr
  broker: ibkr              # explicit execution choice; no symbol fallback
  instrument_overrides:
    MU:
      data_adapter: ibkr
      venue_symbol: MU
      currency: USD
      security_type: STK
      quantity_step: 1
      min_quantity: 1
```

An exact IBKR future keeps engine identity separate from venue resolution:

```yaml
strategy:
  symbols: [ES_202609]       # opaque, unique engine/position key
  market: us_futures
  data_source: ibkr
  broker: ibkr
  instrument_overrides:
    ES_202609:
      data_adapter: ibkr
      venue_symbol: ES       # broker product root
      currency: USD
      instrument_type: contract_quarterly
      security_type: FUT
      exchange: CME
      contract_month: "202609"
      quantity_step: 1
      min_quantity: 1
  symbol_cost_overrides:
    ES_202609:
      multiplier: 50
```

A contract with no registered product or spec, as here, also declares its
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
margin, liquidity, and risk checks, applies the entry minimum notional, and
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
`instrument_type` and `currency`; an IBKR route must also declare
`security_type` and a futures `exchange`. These are execution/accounting facts,
so they are not guessed from multiplier, market name, or ticker shape.

One run maps its single account to one order-adapter instance and venue. This
also excludes mixing Binance spot and USDS-margined derivative clients in one
run, even though both use the same broker name. Separate broker accounts,
incompatible product venues, or currencies require separate `RunConfig` and
runner instances so reconciliation cannot double-count balances or imply
shared funding. Market-data adapters remain independently configurable per
symbol. A caller may group runs for UI or database reporting, but combined PnL,
Sharpe, drawdown, and reporting-currency conversion remain caller-owned.

#### TelegramAdapter (notifications)

Source: behavior is configured from the caller's `config.yaml` `telegram:`
block (held by `RunOptions.telegram_config` and passed explicitly to the
orchestration factory), and secrets come from environment variables.
`librae.orchestration.live.build_live_trader()` builds this reference notifier;
`LiveTrader` only receives the resulting object.

```python
from librae.notifications.config import TelegramConfig
from librae.notifications.telegram import TelegramAdapter, TelegramCredentials

config = TelegramConfig.from_dict(yaml_dict.get("telegram", {}))
creds = TelegramCredentials.from_env("TELEGRAM")
adapter = TelegramAdapter(config=config, credentials=creds)
```

`TelegramAdapter` methods and their corresponding flags (defined in `librae/notifications/config.py`):

| Method | Flag | Default |
|------|------|------|
| `send_signal()` | `notifications.signal` | `True` |
| `send_startup()` / `send_shutdown()` | `notifications.startup` | `True` |
| `send_alert()` | `notifications.error` | `True` |
| `send_status()` | `notifications.status.enabled` | `False` |

#### LiveTrader callback signatures (writing your own db sink or notifier)

`LiveTrader`'s constructor injection points (summarized in `docs/guides/optional-infrastructure.md`) use small protocols or exact callback aliases. They are defined in `librae/live/interfaces.py`, `librae/live/executor.py`, and `librae/live/state.py`. This table is the actual call signature for each.

| Param | Called as |
|---|---|
| `adapter` | callable `adapter(symbol, timeframe, limit, *, drop_incomplete=False) -> pd.DataFrame`, a concrete object with `fetch_ohlcv`, or a per-symbol mapping; UTC `ts` + OHLCV are required and extra point-in-time columns are preserved |
| `on_bar` | `on_bar(run_id, ts, account_id, currency, equity, drawdown, period_return, gross_exposure, net_exposure, concentration, turnover)` — the equity callback, once per point; a start decided again calls it again with the point rewritten, and a bar decided late does not call it ([Data acquisition and ownership boundary](#data-acquisition-and-ownership-boundary)) |
| `on_position_event` | `on_position_event(event, sequence)` — an `OrderEvent` plus its restart-stable sequence; fires on open/add/reduce/close, only after a checkpoint holds the fill. A failed call propagates by default. A sink that declares `durable_position_event_delivery = True` instead has a failed event kept in memory and offered again, in sequence order, every later cycle, so it must be idempotent on `sequence`; the queue is not checkpointed, so a crash drops it. The first refusal sets `position_event_delivery_degraded` and alerts once; the flag clears after `POSITION_EVENT_RECOVERY_CYCLES` clean poll cycles, and only then can it alert again. An event refused for `MAX_POSITION_EVENT_ATTEMPTS` poll cycles, or the oldest once the queue passes `MAX_PENDING_POSITION_EVENTS`, is dropped, so one event the sink never accepts cannot hold back later ones. A dropped sequence is always logged and listed in `dropped_position_event_sequences` for the process; it is also offered as a runtime event, which a runtime-event sink on the same unavailable database will not keep |
| `on_financing_cash_flow` | `on_financing_cash_flow(cash_flow)` — a `FinancingCashFlow`; simulation only |
| `on_runtime_event` | `on_runtime_event(event)` — a `RuntimeEvent`; operational audit trail (state restoration, skipped decisions, halts, halt resets, group failures, simulated margin calls), not a fill. A halt, reset or group failure is offered only after it has happened, stamped with the wall clock, and a failed call for one is logged, never raised. One recorded while the checkpoint is failing is held in memory and offered once a checkpoint lands, so a sink on the same database does not drop it; shutdown offers it or logs it as dropped, and a crash before then loses it, even from a run that restores halted |
| `on_ohlcv` | `on_ohlcv(symbol, timeframe, bar, ts)` — audit projection; `bar` includes OHLCV, `available_at`, and `observed_at`, when the engine first received that version. Best-effort by default: a failed call is logged and not retried. A sink that declares `durable_ohlcv_delivery = True` instead gets at-least-once delivery — the row is queued in the checkpoint before it is offered and dropped only once the call returns, so a failed write or a crash replays it. Sinks must be idempotent either way, and the queue is bounded: reaching the bound drops loudly — each dropped identity is recorded and `ohlcv_audit_degraded` reports it — rather than halting the book for data that is re-fetchable |
| `on_ohlcv_batch` | `on_ohlcv_batch(symbol, timeframe, bars)` — optional many-bar path of the same sink, `bars` being `(ts, bar)` pairs in ts order; the engine uses it for a decision's unrecorded window and a restart's re-read, which can run to thousands of bars, and otherwise sends them through `on_ohlcv` one by one. Only valid with `on_ohlcv`. Best-effort: a failure is logged and the rest skipped. A durable sink's queued rows also go through it, a run of one symbol's rows per call, so it must raise on a failed write as `on_ohlcv` does, and must declare `durable_ohlcv_delivery` as well: the constructor refuses one that does not |
| `on_signal_outcome` | `on_signal_outcome(symbol, ts, signal, price, inputs=...)`; exits pass an extra `signal_type="exit"` kwarg; `inputs` is the bar's validated [signal inputs](#signal-inputs) or None |
| `on_heartbeat` | `on_heartbeat(run_id)` |
| `on_performance` | `on_performance(run_id, account_id)` after a close/reduce/funding event and the current equity callback |
| `warmup_fetcher` | `warmup_fetcher(symbol, tf_ccxt, limit) -> pd.DataFrame` |
| `order_adapter` | `prepare_order(signal)`, `place_order(signal)`, `find_order(client_order_id, symbol)`, `get_order(order_id, symbol)`, `list_open_orders(symbol)`, `cancel_order(order_id, symbol)`, plus mandatory live reconciliation `get_position(PositionRequest)`; all order results follow the cumulative execution-report contract above |
| `execution_identity` | adapter-observed `ExecutionIdentity`; live-only, compared with the order adapter before checkpoint lookup |
| `state_store` | `load(state_key) -> LiveRuntimeState \| None`; `save(state, orders=())` atomically checkpoints state and upserts changed order facts; `restart_durable` declares whether those writes survive the process, and live requires `True`. The checkpoint leaves out an order's placement `error`, so an upsert that carries none keeps the one already recorded |
| `runtime_revision` | caller-owned opaque code/image identity; required in live mode and checked against restored state before broker access |
| `halt_file` | path of the file a live halt is written to before it acts, and a `request_halt()` before it returns, in a writable directory that outlives the process; required in live mode, refused in sim. A start finding a halt there that its checkpoint lacks starts halted, and only `reset_halt()` removes it ([engine usage](docs/guides/engine-usage.md#execution-policy-risk-controls-and-portfolio-diagnostics)) |
| `notifier` | not a plain callable — needs an `.enabled: bool` attribute plus the 5 methods below, each invoked via `getattr(notifier, method_name)(**kwargs)` on a background thread (fire-and-forget) |
| `status_interval_periods` | optional positive polling-period count for status notifications; scheduling is independent of notifier transport configuration |

`notifier`'s 5 methods, with their exact kwargs:

| Method | kwargs |
|---|---|
| `send_signal` | `strategy, symbol, side, price` |
| `send_startup` | `strategy, symbol, mode, run_id` |
| `send_shutdown` | `strategy, symbol, reason` |
| `send_alert` | `title, message` |
| `send_status` | `strategy, symbol, equity, drawdown, period_pnl, num_periods, position` |

All integrations default to `None` in direct `LiveTrader` construction except
the required market-data adapter. Live mode rejects construction without an
order adapter and durable state store. The orchestration factory is the only
place that selects the repository's built-in implementations.

#### parse_with_config (CLI + YAML merging)

A strategy's `run.py` uses this set of functions to merge CLI args with config.yaml.
Nested blocks like `telegram` are automatically split off as a dict, bypassing argparse.

```python
from librae.orchestration.cli import base_parser, parse_with_config, setup_logging

p = base_parser("My strategy")
args = parse_with_config(p, config_path=Path(__file__).parent / "config.yaml")
# args.mode, args.dry_run      ← runtime flags (argparse)
# args.strategy                ← dict from config.yaml's strategy: block
# args.telegram                ← dict from config.yaml's telegram: block
```

## Optional reference database flows

These are optional persistence integrations, not the engine's acquisition
path: the engine never reads market or factor data from the database on its
own. The diagram shows which reference writers fill which tables.

### Who owns which table

A table is Librae's when an engine path reads or writes it: the live runtime's
callbacks and state store, the schema revision gate, or the console. Its definition then sits beside the code that depends on its shape,
so changing either is one reviewed diff. `timescale_init.sql` holds those
tables and nothing else, and
[`test_schema_ownership.py`](tests/db_tests/test_schema_ownership.py) fails
when a table has no such reader or writer.

Everything else is the caller's, however many of the caller's projects share
it: collected market data, third-party factors, ingestion coverage
bookkeeping, inventories of what has been collected, a persisted instrument
master (the engine resolves
instruments from `librae.config.symbols`, never from a table),
instrument-specific stores. The caller defines those
tables, migrates them, and writes their read and write functions, then hands
the engine prepared point-in-time data (see
[External market data and factors](docs/guides/external-data.md)). They may
live in the same database and join to Librae's tables without being defined
here.

`timescale_init.sql` is the *current* schema and stamps its revision; bringing
an existing database to it is the deployment's job, specified by the diff of
`timescale_init.sql` between versions (see
[Schema revisions](docs/guides/optional-infrastructure.md#schema-revisions)).
A shared deployment's upgrade migrations are applied by the deployment's own
repository, such as the maintainer's data repository; Librae only provides the
current schema and its revision number.

```mermaid
flowchart TD
    subgraph backtest["Backtest result writes"]
        save_signal["save_signal_results()"] --> b_signal_events[("signal_events")]
        save_signal -- store_bars --> b_run_bars[("run_bars")]

        save_strategy["save_strategy_results()"] --> b_backtest_runs[("backtest_runs")]
        save_strategy --> b_equity_curve[("equity_curve")]
        save_strategy --> b_position_events[("position_events")]
        save_strategy --> b_funding[("financing_cash_flows")]
        save_strategy --> b_strategy_perf[("strategy_performance")]
        save_strategy --> b_signal_events
        save_strategy -- store_bars --> b_run_bars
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
| Discrete event/record table (each row is one independently-occurring event or record) | plural | `backtest_runs`, `position_events`, `signal_events`, `runtime_events`, `run_bars` |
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
| `available_at` | earliest safe observation time of one bar version; late corrections may be non-monotonic across `ts` | `run_bars`, the `on_ohlcv` bar |
| `observed_at` | wall-clock time a sim/live engine received one bar version, kept by a queued row across retries and restarts; a bar first stored by a restart's re-read carries the restart's time; NULL for bars a backtest stored, which it replayed rather than observed | `run_bars`, the `on_ohlcv` bar |

### Current tables

| Table | Purpose | PK / FK | Hypertable |
|---|---|---|---|
| `backtest_runs` | run hub and resolved strategy/execution/risk configuration, 1 row / run | PK `run_id` | no |
| `equity_curve` | currency-labeled per-account equity, return, drawdown, exposure-state, concentration, and turnover | unique `(run_id, account_id, ts)`; `run_id` FK → `backtest_runs` CASCADE | yes (`ts`) |
| `position_events` | currency-labeled account position lifecycle events (open/add/reduce/close), including exit execution costs and prorated entry costs on closes | `run_id` (nullable), no FK: deleting a run must delete these rows too, as a replacing backtest save does | yes (`ts`) |
| `financing_cash_flows` | applied financing (perpetual funding or short borrow) rate, mark, position, multiplier, and account cash flow | unique `(run_id, account_id, symbol, kind, ts)`; `run_id` FK → `backtest_runs` CASCADE | yes (`ts`) |
| `runtime_events` | operational audit trail (restarts, skipped decisions, halts, halt resets, group failures, simulated margin calls) — not a fill; `event_type` is a small, deliberately closed set (`RuntimeEventType` in `librae/core/executor.py`), with the specific skip reason as a free string in `detail` | unique `(run_id, ts, event_type, COALESCE(symbol, ''))`; `run_id` FK → `backtest_runs` CASCADE | yes (`ts`) |
| `strategy_performance` | currency-labeled generic period, trade, PnL, cost, and portfolio diagnostics, and whether the account went bankrupt, 1 row / account / run | PK `(run_id, account_id)`; `run_id` FK → `backtest_runs` CASCADE | no |
| `run_bars` | the bars one run saw, under the run's six-field subscription identity: for sim/live the primary bars behind each decision and later versions of decided bars (see [Data acquisition and ownership boundary](#data-acquisition-and-ownership-boundary)); a backtest's inputs only when saved with `store_bars=True` | unique `(run_id, symbol, ts, available_at, open, high, low, close, volume)` `NULLS NOT DISTINCT`, where a missing volume is stored as NULL and read back as NaN; `run_id` FK → `backtest_runs` CASCADE | yes (`ts`) |
| `signal_events` | signal-quality monitoring (the strategy's raw signals, not fill records) | `run_id` (nullable), no FK: deleting a run must delete these rows too, as a replacing backtest save does | yes (`ts`) |
| `librae_schema_revision` | authoritative reference-schema revision; writable only by the table owner | singleton PK | no |
| `execution_runtime_state` | latest durable sim/live checkpoint, one row per strategy state key | PK `state_key`, FK `run_id` → `backtest_runs` CASCADE | no |
| `broker_orders` | durable broker order lifecycle records, with the error a failed placement raised | PK `state_key` + `client_order_id` | no |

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
Forward return, MFE, and MAE are derived on demand by
`compute_signal_outcomes()`, one symbol at a time, for local callers and the
console alike; no derived outcome table is maintained.

#### Signal inputs

A row is a nonzero `entry_signal` or `exit_signal` feature value, in a backtest
save and in sim/live alike. To record why, a strategy sets the same bar's
`signal_inputs` feature column to a dict of the values the signal was decided
from, for example `df["signal_inputs"] = df[["zscore", "atr"]].to_dict("records")`.

- It is stored as given in `signal_events.inputs` (JSONB); a bar with no dict
  stores NULL, and `timescale_reader.load_signal_events()` reads it back.
- Keep it to a handful of scalars, not windows or series: it is written with
  every signal.
- Values are numbers, strings, booleans or None, under string keys. NaN is
  stored as null; an infinite number or any other value is refused. A
  backtest save raises before writing; sim and live log a warning and store
  that signal without inputs, since an explanation must not stop trading.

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
[`timescale_writer.py`](librae/db/timescale_writer.py) and
[`timescale_reader.py`](librae/db/timescale_reader.py). Writer helpers
distinguish single-table writes, partial updates, multi-table saves, and
aggregate refreshes. Reader helpers distinguish small
lookups, DataFrame loads, and derived results.

A call to a server that stops answering ends on the connect, TCP and keepalive
bounds every pooled connection carries
([`librae/db/__init__.py`](librae/db/__init__.py)) rather than on the OS TCP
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

Repo-wide writing rules for docs and comments live in
[CONTRIBUTING.md](CONTRIBUTING.md#writing-docs-and-comments).
