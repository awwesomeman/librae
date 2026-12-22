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
- A signal observed on bar T uses the next observed bar's selected price field
  as its reference. Offset 1 is the observed bar after that reference bar, so
  offset N ends at the same close whichever field is selected: from `open` it
  spans the reference bar and N more, from `close` N bars.
- `direction` is explicit and independent of whether the source event is
  labeled entry or exit.
- Returns, MFE, and MAE are gross hypothetical percentage outcomes. They do
  not include commissions, slippage, liquidity, position sizing, or other
  execution constraints.
- MFE and MAE are non-negative excursion magnitudes. From an `open` reference
  they include the reference bar's own high and low; from any other field they
  start on the bar after it, because nothing follows a `close` and what follows
  a `high` or `low` inside its bar is unknown.
- Recent signals have shorter forward histories. Compare the valid sample count
  at each horizon instead of assuming a constant denominator.

Use these functions to study the signal itself. Use `Backtest` when you need
portfolio state, fills, costs, risk controls, or performance metrics. The
database schema and the console's Signal page are described in
[Optional infrastructure](optional-infrastructure.md).
