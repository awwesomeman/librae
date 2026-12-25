# Signal outcome analysis

Librae can evaluate raw signal behavior without running a portfolio backtest
or connecting a database. This is useful for checking forward returns,
maximum favorable excursion (MFE), and maximum adverse excursion (MAE) before
execution and position sizing are introduced.

## Basic workflow

```python
from librae import compute_signal_outcomes

symbol_ohlcv = df.xs(symbol, level="symbol")
signal_ts = symbol_ohlcv.index[
    symbol_ohlcv["entry_signal"].astype(bool)
]

outcomes = compute_signal_outcomes(
    signal_ts,
    symbol_ohlcv,
    max_periods=60,
    direction="long",
    price_col="open",
)
```

Summarizing and charting `outcomes` (e.g. median/p75 MFE-MAE by horizon) is
caller-owned. See
`examples/trade_report.py` for the corresponding compute → tabular-report
pattern.

## Interpretation

- Analyze one symbol at a time. Cross-sectional aggregation belongs in the
  research layer, where weighting and sampling assumptions can be explicit.
- Three bars matter: the signal's own bar, the *reference bar* right after it,
  whose selected price field returns start from, and the bar each horizon ends
  on. Offset N counts from the reference bar and ends at the close N observed
  bars after it, which is N + 1 bars after the signal's. That close is the same
  whichever field is selected: from `open` an offset spans the reference bar and
  N more, from `close` N bars.
- The console's **Bars after signal** counts the reference bar as the first and ends at an open,
  as a trade with market orders does: its N goes from the reference bar's open to the open N bars
  later. Offset N − 1 from `open` holds the same bars and ends at the close just before that open.
- `direction` is explicit and independent of whether the source event is
  labeled entry or exit.
- Returns, MFE, and MAE are gross hypothetical percentage outcomes. They do
  not include commissions, slippage, liquidity, position sizing, or other
  execution constraints.
- MFE and MAE are non-negative excursion magnitudes. From an `open` reference
  they include the reference bar's own high and low. What follows a `high` or
  `low` inside its bar is unknown except the close, so from any other field they
  count the reference bar's close and then the bars after it.
- Recent signals have shorter forward histories. Compare the valid sample count
  at each horizon instead of assuming a constant denominator.
- An average return says little on its own, as the market itself drifts, and signals
  closer together than the horizon share most of their bars. Compare it with the
  average bar's, and count only signals whose windows share no bar as observations.
  The console's Signal page does both.

Use these functions to study the signal itself. Use `Backtest` when you need
portfolio state, fills, costs, risk controls, or performance metrics. The
database schema and the console's Signal page are described in
[Optional infrastructure](optional-infrastructure.md).
