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
`contract_month`, and `roll` for a continuous series the engine
[rolls](#rolling-a-position-on-the-schedule)). Any other unregistered symbol needs `instrument_overrides`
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
   [`librae/live/executor.py`](../../../librae/live/executor.py), and a worked
   route is in the "Per-symbol overrides" section of
   [`run-configuration.md`](../../architecture/run-configuration.md#per-symbol-overrides-runconfigsymbol_cost_overrides).
2. **Broker-specific rules** — which fields a given broker actually needs
   are documented in that adapter's module docstring:
   `librae/brokers/{shioaji,crypto}_adapter.py`.
3. **The real-world value** (which `exchange` code, which `security_type`) —
   this is the broker's own contract data, not something Librae can look up
   for you. Check the broker's contract search (Shioaji's `api.Contracts`, or `exchange.load_markets()` for a CCXT venue).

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
expected. A date-only stamp (midnight) is refused too: UTC midnight (08:00
Taipei) falls outside every session, and Taipei midnight after a trading day
lies in its night session, so the error names the stamp expected.
`period_start` returns the stamp for any instant inside the trading day, such
as 09:00 Taipei time. Only trading days have a stamp; a vendor row for a
closed day raises.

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
its checks are under [Backtest data contract](backtest.md#backtest-data-contract)),
unless the engine rolls it. A direct `Backtest` and a `RunConfig` choose the
rule the same way:

| Your series | Declare | Roll rule |
|---|---|---|
| A registered alias read from its own source, such as Shioaji's `TXFR1` | nothing | the venue's alias rule, or the `contract` column when the bars carry one |
| Your own continuous series of a known product, such as `TXR1` | `{"product": "TX", "continuous_alias": True}` in `instrument_overrides` | a `contract` column on every bar; without it the run is refused |
| One exact contract | `{"product": "TX", "contract_month": "202611"}` | no switch, but an end: exit so the order fills by the contract's last bar |
| A continuous series the engine rolls | `"roll": True` added to the series' declaration | the product's schedule: the engine [rolls the position](#rolling-a-position-on-the-schedule) |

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
H1 bars but is slow for years of M1 bars. Without `roll` the `contract`
column puts the series under the rule above, exit before the switch; with it
the engine [rolls the position](#rolling-a-position-on-the-schedule).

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

### Rolling a position on the schedule

`roll: true` in a symbol's `instrument_overrides` has the engine roll its
positions on its product's schedule, in every mode; the
[futures roll decision](../../decisions/2026-12-10-engine-futures-roll.md)
gives the reasons. The strategy orders the continuous symbol as before,
`Context.positions` stays keyed by it, and it is never in
`Context.exit_before_roll`. The key is refused on a symbol that is not a
continuous series, on a registered next-month alias (`TXFR2`, `MXFR2`,
`TMFR2`), on a product without a schedule and on bars longer than a session
(`W1`). Without it nothing changes.

**Bars.** A rolled symbol's bars are the held contract's raw bars, as
`splice_contract_bars` builds them: `contract` on every bar, the contract the
schedule holds on its session, and a positive `previous_contract_open` on each
switch bar (the first bar of a new contract) and on no other. The alias rule
is not accepted. A backtest checks every bar before its first and raises; a
simulation or live run checks each bar it processes and halts
(`Contract Schedule Mismatch`), filling nothing on it. Neither column reaches
`Context` bars; features read them from the frame or `ctx.market_data`.

**The switch bar**, at its open, before anything else fills on the symbol:

1. Market exits of a held position fill on the expiring contract at
   `previous_contract_open`: a `close` without a limit (a reversal's close
   included; one in a group fills on its own, and the rest of the group then
   trades as usual), a `PortfolioWeights` target of zero or of the other
   side, which closes it whole, and then a queued engine exit such as a
   margin-call reduction. The exposure limits apply as on any bar.
2. What remains rolls: a close at `previous_contract_open`, then an open of
   the same side and quantity at the bar's open, both with reason `roll`. The
   open keeps the closed position's `group_id`, and its stop and take-profit
   move by the spread, the bar's open minus `previous_contract_open`.
3. Entries and adds fill on the new contract at the open, and stops and
   take-profits are checked on it, as on any bar.
4. An intent for the symbol carrying a price (a limit, stop or take-profit),
   decided on the bar before or resting, is skipped with the rest of its
   group (`decision_skipped`, reason `contract_roll`): its price was set
   against the expiring contract. A market entry with a stop or take-profit
   attached is skipped too.

Steps 1 and 2 pay the cost model's costs, are neither capped by bar volume or
ADV nor count against them (the bar's volume is the new contract's), and
assume the expiring contract tradable. The open leg needs its side tradable
on the bar (`can_buy`/`can_sell`), or a backtest raises and a simulation halts
(`Roll Incomplete`) with the position left on the expiring contract. A halted
account does not roll: its exits still fill at step 1, and a backtest raises
if a position is left. A target that only resizes the position, and a
rebalance residual, trade on the new contract after the roll.

In a backtest or simulation, the symbol's exits for the rest of the switch
session (closes, reductions, stops, take-profits and queued exits) are not
capped by bar volume either, though they count toward it; entries and adds
keep the cap, and every order keeps the ADV cap. The previous bar a fill is capped by there is the new
contract's, which trades a fraction of the expiring one's volume until it
expires (TAIFEX daily volume, TX and MTX: 15-19% on the switch sessions of
2026-09-15 and 2026-12-15). <!-- date-ok -->

**Records.** Each leg is an ordinary position event, and `contract` names the
contract every fill of a rolled symbol traded (NULL for any other symbol).
The roll's close is a closed trade like any other; the open starts a new
position at the new contract's open, with `entry_at` and `periods_held`
restarting there. At the roll's instant equity moves by the two legs' costs
only: the spread is not PnL. Reports separate roll trades by reason `roll`.
The trade and signal outcome analytics end a forward walk at its anchor
contract's last bar, so no horizon crosses a switch.

**Expiry.** A rolled position holds the contract the schedule names at its
`entry_at`. One still held at a bar starting after that contract's last
trade, because the bars stopped or the account halted before the switch,
fails a backtest and halts a simulation (`Contract Bars Ended`), keeping no
close. Until then a simulation neither fills nor values a position its
halted account did not roll on the bars that price the next contract: the
position keeps its last mark.

**Live.** Live orders go out after a bar completes, so the roll is queued
after the last bar before the switch, known in advance from the schedule, and
sent at the switch bar's start:

- The queue is every exit of the decision, a position's on the contract it
  holds; a market close of what they leave of the position, on that
  contract; a market open of the same side and quantity on the new contract,
  which keeps the position's `group_id`; then every entry of the decision, a
  rolled series' on the new contract. Intents carrying a price are skipped as
  on the switch bar. Every order in the queue waits for the switch bar's
  start; a fill stamped up to a minute before it counts in the switch bar,
  that being the venue's clock. With no decision on that bar,
  or one held back by working orders or a target rebalance, the roll is
  queued on its own at the next poll; a rebalance under way plans its next
  leg on the next bar, from the rolled book.
- Every order and position read of the series names a dated contract, never
  its alias: an exit the contract its position holds, which is the
  schedule's at its entry fill, and an entry the contract of the bar it fills
  on. With `decide_at` that is the bar starting at the decision time, so a
  time at the switch session's open decides as the switch bar's: entries go
  to the new contract and intents carrying a price are skipped. The order
  adapter resolves each contract's venue symbol
  (`dated_contract_symbol`); a run whose adapter lacks it does not start. A
  lookup the venue leaves unanswered fails the cycle before the strategy
  decides, and the next poll decides the bar again. An add to a position on
  a contract the schedule has left is refused (`Live Order Preflight
  Rejected`).
- The legs use the market time in force (`ioc`) and no risk limit, volume
  cap or minimum: the roll leaves the exposure unchanged. The open goes out
  only after the close filled. Either leg ending in any way but filled, the
  venue preparing either for another quantity, or the open's free balance
  short or unreadable, halts the account (`Roll Incomplete`), its message
  naming what the ledger holds; nothing retries while halted. Pausing
  entries does not drop the open, the post-fill risk check does not judge
  it, and a restart keeps both legs.
- A series whose close filled is owed its open until a fill of the series
  puts a position on again. Any halt before then, `Roll Incomplete` of
  another series' leg included, leaves it flat and names it (`left flat by a
  roll whose open has not filled`); the strategy decides nothing while an
  open is owed. A flatten drops the open, and a roll's close still working
  then only closes.
- A position of the series is valued at its latest fill until its next bar,
  since around a switch the last bar may price the other contract. A
  position's contract is the schedule's at its entry fill's time, so an entry
  fill stamped in another contract's session halts the account
  (`Contract Schedule Mismatch`).
- A halted account does not roll: once the switch bar's session starts it
  alerts `Roll Skipped While Halted`. After `reset_halt()`, once a
  reconciliation round has matched the book, a position still on its old
  contract rolls and an owed open goes out, at the next bar's start or at
  once if that has passed.
- [Reconciliation](live-operations.md#reconciliation-live-only) reads the
  series per dated contract.
