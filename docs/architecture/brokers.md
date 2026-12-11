# Broker Adapter Design (`librae/brokers/`)

Part of the [architecture](../../architecture.md).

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
- Reconciliation reads (`get_position`, `list_open_orders`, `get_balance`) and order status reads (`get_order`, `find_order`) raise `BrokerUnavailableError` (from `librae.integrations`, chained from the SDK error) only for failures the adapter knows are transient: the venue gave no answer and the read had no effect. Everything else, including authentication and permission errors, propagates unchanged and fails closed, so an adapter that cannot tell the two apart classifies nothing. `CryptoAdapter` maps ccxt's `NetworkError` family except `InvalidNonce`, a client-side fault the venue answered; ccxt files some refusals no retry clears in that family too (Binance's `-2015` once a session has authenticated, an unparsed 4xx reply), which only the engine's time bound ends. `IBKRAdapter` raises it when its client is not connected, because ib_async empties its position, trade and account caches once it processes a socket drop (ib_async 2.1.0 `Client._onSocketDisconnected` calls `Wrapper.connectionClosed`, which resets them), and they would then read as a flat book; nothing in Librae reconnects that client, so a drop halts at the engine's bound and needs a process restart. Its status reads look in the trade cache first and, finding it empty on a dropped session, fall back to the completed-order lookup, which ib_async refuses with `ConnectionError("Not connected")`, so they raise it there. A drop ib_async has not processed yet, because its event loop has not run since, still serves the old caches and reports the client connected; nothing detects that window. `ShioajiAdapter` maps the SDK's connection, timeout and maintenance errors (`ShioajiConnectionError`, `ShioajiTimeoutError`, `SystemMaintenance`, per the shioaji 1.7.0 type stub; which one a network blip raises is unverified live). How the engine tolerates the type is in [engine-usage.md](../guides/engine-usage/live-operations.md#reconciliation-live-only) and its persistent poll errors. Order placement and cancellation are outside this contract: a cancel's own read after the cancel went out keeps its SDK error, and only a cancel that sent nothing may raise the type, as `IBKRAdapter.cancel_order` does by reading an order that is no longer open instead.
- `place_order` raises `OrderRejectedError` (from `librae.integrations`, chained from the SDK error) only for a refusal the adapter knows left no order at the venue, with `account_fault=True` when the account rather than the order was refused (credentials, permissions, clock). Everything else propagates unchanged and is an unknown outcome. `CryptoAdapter` raises it for any failure before `create_order`, since nothing has been sent (missing credentials is an account fault), and for `create_order` failures only by exact ccxt type against the allowlist in `crypto_adapter.py`, so a class ccxt adds later stays unknown. That allowlist is verified offline for Binance error bodies only; its source and the single-request assumption are recorded beside it. The IBKR and Shioaji adapters classify nothing: both SDKs return a trade object from placement, and which of their exceptions would mean a definite refusal is unverified; a refusal they report as an order status already takes the rejected path. What the engine does with each outcome is in [engine-usage.md](../guides/engine-usage/order-contracts.md#related-multi-leg-order-contract).
- CCXT's unified order shape is normalized directly; base-currency fees are converted at the reported average price, while an unrelated fee currency fails closed. Shioaji and IBKR may initially return only an acknowledgement, so their adapters retain/query the broker trade object and enrich cumulative fills from deals/fills. If execution time or explicit commission is not yet available, the report remains invalid and no local fill is invented from order price or `CostModel`.
- `librae/brokers/base.py` only provides pieces that are genuinely shared and byte-for-byte identical: static metadata, credential loading, completed-bar filtering, and canonical order validation/rounding. `CredentialConfig.from_env(prefix)` uses `{PREFIX}_{FIELD}` (e.g. `SHIOAJI_API_KEY`, `BINANCE_API_KEY`). `CryptoAdapter`/`CryptoCredentials` are exchange-agnostic (they pick a CCXT backend via `exchange_id`); only Binance is wired up today, using `BINANCE_*` as the prefix — adding a second crypto exchange means reusing the same class with a different prefix (e.g. `OKX_*`), no changes to the shared logic needed.
- OHLCV returns a uniform schema: `[ts, open, high, low, close, volume]`, with `ts` as the UTC-aware bar-start datetime and `volume` NaN where the source reports none ([data contract](../guides/engine-usage/backtest.md#backtest-data-contract)); timeframe-string conversion is shared via `librae/core/utils.py` (`interval_to_timedelta` etc.), not reimplemented per adapter.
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
  minute that may lack trades is not served as complete. While `kbars()`
  fails or answers without settling such a minute, its retries back off and
  a poll for complete bars raises, so the engine reports a failing fetch
  rather than a quiet feed. Once the SDK's calls, the poll's contract lookup
  included, have raised any SDK error for two query spacings with none going
  through, the next poll that fails while the market is in session raises
  `BrokerSessionLostError` (`librae.integrations`), which
  ends `LiveTrader.run` without a clean stop, once its state is written, so the
  process supervisor starts it again with a new login
  ([rules](../guides/engine-usage/live-operations.md#data-readiness-and-staleness-live-and-sim)). The rules and
  their evidence are in `librae/brokers/shioaji_stream.py`. That path is
  verified on TAIFEX futures only: a `fetch_ohlcv` without dates of any other
  contract (stock, index, option) raises `ValueError` rather than poll
  `kbars()`, so those need `start`/`end`; dated fetches read `kbars()`.
  `LiveTrader` polls without dates, so it refuses such a symbol on a
  Shioaji route at construction.
- `CryptoAdapter` keeps the CCXT unified symbol as `venue_symbol`. A delivery future must set `contract_month`, checked against CCXT market `expiry`; spot and perpetual markets cannot carry that field. Binance continuous klines remain a data/research API and are explicitly rejected by order/position paths instead of being mistaken for an orderable contract.
- On a CCXT contract market, `CryptoAdapter` sends every `reduce`/`close` order (including a flip's reduction leg) with CCXT's unified `reduceOnly`, so a stale local book makes the venue refuse the exit instead of opening opposite exposure; spot and `open`/`add` orders never carry it. The derivatives account must be in one-way (net) position mode: the engine holds one net position per instrument and never sends `positionSide`, and Binance USD-M rejects `reduceOnly` in hedge mode while requiring `positionSide` there (source: Binance USD-M Futures REST API, New Order; ccxt `binance.create_order` docstring). `CryptoAdapter.verify_venue_setup` reads the mode through ccxt's `fetch_position_mode` for each configured contract market and refuses hedge mode or no answer; a venue whose ccxt class does not declare `fetchPositionMode` in `has` starts unverified with a warning, even if it implements the method, because that answer's semantics are unverified. The same check refuses a symbol whose declared `instrument_type` (spot versus `contract_*`) disagrees with the CCXT market, because decision preflight follows the declaration while `prepare_order` follows the market. It also reads each contract's margin mode (`fetch_margin_mode`) and refuses anything but cross margin, the one account the engine margins, and reads each rate-basis contract's leverage (`fetch_leverage`): a configured `leverage` must match it, and without one the venue's initial rate may not exceed the instrument's, or the venue would refuse entries the engine admits; a venue that declares neither method starts unverified with a warning. For a contract declared with notional brackets it reads the venue's (`fetch_leverage_tiers`) and refuses a declaration looser anywhere up to the cap the run's leverage allows (lower maintenance at some notional, a higher cap, a higher `max_leverage`), since the engine would admit or keep positions the venue refuses or liquidates; a stricter one starts with a warning. Without a configured `leverage`, the venue's own leverage must also allow the engine's cap, because a higher leverage reaches fewer brackets. Tiers whose floors, caps or maximum leverage do not form such a table refuse the start. Only Binance's linear contracts are compared: ccxt 4.5.66 fills the unified tier fields with notional only there (`binance.parse_market_leverage_tiers`; a COIN-M tier carries quantity, `okx.parse_market_leverage_tiers` contract sizes), so any other contract, or a class that reports no tiers, starts unverified with a warning ([decision](../decisions/2026-12-05-account-level-margin.md#amendment-2026-12-06-notional-brackets)).

## Broker symbol discovery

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
discovery convenience from silently changing live exposure. Backtest and sim
roll a continuous series only when it is declared `roll`, on its product's
schedule and from bars naming each contract
([rolling a position](../guides/engine-usage/instruments-and-futures.md#rolling-a-position-on-the-schedule));
a live run refuses the key. Otherwise a backtest refuses a continuous-series
position held through a contract switch rather than booking the gap between
contracts: where the bars name their contract, the switch is where it
changes; a registered TAIFEX alias read from its own source switches in its
final settlement session; any other continuous series without contracts is
refused (see the
[backtest data contract](../guides/engine-usage/backtest.md#backtest-data-contract)).
Neither runtime settles a contract at expiry: a dated contract still held
once it has stopped trading, by its listed last trading day or a whole
period of its calendar without a bar, fails a backtest; a simulation halts
on one only when its listed day makes that certain, and alerts otherwise
(see
[which roll rule applies](../guides/engine-usage/instruments-and-futures.md#which-roll-rule-applies)).

For a `RunConfig`, use `candidate.canonical_symbol`,
`candidate.instrument_override()`, and `candidate.cost_override()` to build the
two existing per-symbol maps programmatically; `instrument_override()` names no
`data_source`, so a run mixing sources adds it. Discovery never guesses
commission, tax, margin policy, account, or trading calendar.

## Broker API compatibility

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
