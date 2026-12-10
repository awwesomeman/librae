# Instruments and futures bars

Declaring an instrument, and the timestamp, cost and roll rules for daily
futures bars. Part of the [engine usage guide](../engine-usage.md).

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
   [Account margin](accounts-and-margin.md#account-margin)). Instrument
   metadata is defined by `SymbolInfo`; the
   broker request boundary is
   `PositionRequest`/`OrderRequest` in
   [`librae/live/executor.py`](../../../librae/live/executor.py), and both are walked
   through with worked IBKR stock and futures examples in the "Per-symbol
   overrides" section of
   [`run-configuration.md`](../../architecture/run-configuration.md#per-symbol-overrides-runconfigsymbol_cost_overrides).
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
[Account margin](accounts-and-margin.md#account-margin)).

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
its checks are under [Backtest data contract](backtest.md#backtest-data-contract)). A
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
[operational runbook](../operational-runbook.md#expired-contracts-in-a-simulation)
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

### Rolled series from per-contract bars

A rolled series is each held contract's raw bars, switched on the product's
roll schedule (`roll_schedule` on `ProductInfo`). For TAIFEX index futures
(`TX`, `MTX`, `TMF`) a month is held until the session before its final
settlement session (`taifex_final_settlement_day`, which defers past
closures); from that session's first bar, in every `session_mode` and
intraday, the series holds the next month. When a closure precedes the
settlement session, the switch is the last session before the closure. The
[futures roll decision](../../decisions/2026-12-10-engine-futures-roll.md#2-the-schedule-belongs-to-the-product)
gives the reasons.

`splice_contract_bars` builds the series from one frame per dated contract,
keyed `<product><YYYYMM>`:

```python
from librae import splice_contract_bars

rolled = splice_contract_bars({"TX202611": nov, "TX202612": dec}, "TX")
```

Every bar gets `contract`; the first bar of each new contract also gets
`previous_contract_open`, the expiring contract's open at that bar's start
(the price a roll's close trades at). The splice refuses a contract the
schedule holds with no bar in its sessions, a new contract whose bars miss
the start of its roll session, and a switch bar without a positive open on
either contract. It labels each bar's session in Python, which suits D1 and
H1 bars but is slow for years of M1 bars. Until the engine rolls positions, the `contract` column
puts the series under the rule above: exit before the switch.

Executions use raw prices. Features may use an additive adjustment, built from
the same two columns, but only back to the contract held at the decision:

- `roll_offset(bars)` sums each switch bar's spread (`open` minus
  `previous_contract_open`) up to each bar. `bars["close"] - roll_offset(bars)`
  is the forward-adjusted series: point-in-time, but its level depends on
  where the data starts, so precompute only its differences (point returns,
  ranges, the gap between two averages).
- `adjust_to_held_contract(window)` moves a window's prices to its last bar's
  contract. On a window ending at the decision bar it uses no later bar and
  does not depend on where the window starts. Applied once to the whole
  sample, it is look-ahead: earlier values carry later rolls, and
  `validate_feature_causality` fails.
- Anything divided by a price (percentage returns, ratios, volatility as a
  fraction) takes a raw price as its denominator, or is computed on
  `adjust_to_held_contract` of the window ending at the decision. Features on
  price levels use that window too.
