"""Market-level configuration for backtesting.

A small built-in registry, one entry per market type (crypto, tw_futures,
us_equity), each holding cost parameters shared across every instrument
traded in that market — commission rate and floor, tax, slippage, and the
short-sale margin terms a regulator sets for its spot (the per-contract
commission is per product, in symbols.py), plus
tick_size as a low-stakes approximate default (it only feeds a slippage-cost
estimate, not PnL or margin, so a market-wide value is an acceptable default
where one tick is a similar share of the price across the market — override
per-symbol in librae/config/symbols.py when precision matters). Where it is
not, as across crypto pairs, a simulated fill pays slippage_rate instead.

This registry is a plain Python dict rather than a bundled markets.yaml:
the built wheel includes only .py files without extra packaging config, so
a data file would be missing after `pip install librae` and get_market()
would raise FileNotFoundError for any built-in market. A handful of
hardcoded entries needs no parser, no packaging config, and can't go
missing from the wheel.

Registering your own market doesn't require editing this file at all:
get_market(name, markets={...}) / CostModel.from_config(config, markets={...})
take a caller-built registry that bypasses this one entirely.

multiplier is NOT here — mirrors mainstream frameworks (e.g. QuantConnect
LEAN's symbol-properties-database.csv, which uses a market-wide wildcard
row for equities but an explicit row per futures root): it directly scales
PnL and notional, and for a market with heterogeneous products (e.g.
tw_futures: TX=200 vs MTX=50 vs TMF=10) a single market-level number is
actively wrong for most of them. See librae/config/symbols.py — spot
instruments default to 1.0 automatically (a mathematical invariant, not a
guess); contract_* instruments require it from their product or symbol, no
fallback. A contract's margin is the instrument's for the same reason: an
exchange sets it per product, so it lives with the product or symbol.

Per-instrument details (symbol, min_qty, exchange) belong to the broker layer.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from librae.core.margin import START_OF_TIME, MarginSpec, MarginTerms


@dataclass(frozen=True)
class MarketConfig:
    """Market-level configuration for backtesting.

    Used by CostModel.from_market() to build a cost model, along with the
    per-symbol multiplier (always) and tick_size (when overridden) from
    librae/config/symbols.py's SymbolInfo, and the per-product
    commission_per_contract from its ProductInfo.

    ``short_sale_margin`` is the rate-basis margin of a spot short, a
    regulation and so market-wide; None means spot cannot be sold short there.

    ``slippage_ticks`` and ``slippage_rate`` are per side and add
    (``CostModel.calc_slippage``).
    """

    name: str
    commission_rate: float
    min_commission: float
    tax_rate: float
    slippage_ticks: float
    tick_size: float
    volume_impact_ticks: float = 0.0
    short_sale_margin: MarginSpec | None = None
    slippage_rate: float = 0.0

    def __post_init__(self) -> None:
        if self.short_sale_margin is not None and self.short_sale_margin.basis != "rate":
            raise ValueError(f"market {self.name!r} short_sale_margin must be rate-basis")


# Built-in reference markets — see this module's docstring for why these
# are plain dataclass instances rather than a bundled YAML file.
_BUILTIN_MARKETS: dict[str, MarketConfig] = {
    "crypto": MarketConfig(
        name="crypto",
        commission_rate=0.001,
        min_commission=0.0,
        tax_rate=0.0,
        # A live order's reserve; simulated fills pay _SIMULATED_CRYPTO's.
        slippage_ticks=2,
        tick_size=0.01,
        # Crypto spot sells owned inventory with no borrow (CryptoAdapter
        # refuses a spot short open), so it has no short-sale terms.
    ),
    "tw_futures": MarketConfig(
        name="tw_futures",
        # Broker commission is charged per contract and differs by product,
        # so it lives on each product in symbols.py, not here. TAIFEX does not set it: taifex.com.tw's feeSchedules page
        # states the exchange only regulates its own clearing fee, and the
        # broker fee is negotiated with no exchange-mandated floor.
        commission_rate=0.0,
        min_commission=0.0,
        # tax_rate verified via taifex.com.tw: 股價指數期貨類 交易稅 =
        # 契約金額 x 十萬分之2, flat rate regardless of contract size — same
        # for TX/MXF/TMF.
        tax_rate=0.00002,
        slippage_ticks=1,
        tick_size=1.0,
        # TAIFEX margin is per contract and per product: see the products in
        # symbols.py.
    ),
    "us_equity": MarketConfig(
        name="us_equity",
        commission_rate=0.0,
        min_commission=0.0,
        tax_rate=0.0,
        slippage_ticks=2,
        tick_size=0.01,
        # Reg T requires 150% of a short's market value at initial margin,
        # its proceeds plus 50% (12 CFR 220.12,
        # https://www.law.cornell.edu/cfr/text/12/220.12); the proceeds are
        # credited to cash, so the requirement on equity is 50%. FINRA Rule
        # 4210 (https://www.finra.org/rules-guidance/rulebooks/finra-rules/4210)
        # sets maintenance on a short at $5 or more at the greater of $5 per
        # share and 30% of market value; the per-share floor binds only below
        # about $16.67 and is not modelled.
        short_sale_margin=MarginSpec(
            basis="rate",
            terms=(MarginTerms(effective_at=START_OF_TIME, initial=0.5, maintenance=0.3),),
        ),
    ),
}

# A rate, not ticks: a tick is a different share of the price in every pair.
# 5 bps is a conservative estimate for liquid pairs and too low for thin ones.
_SIMULATED_CRYPTO = replace(_BUILTIN_MARKETS["crypto"], slippage_ticks=0, slippage_rate=0.0005)


def simulated_market(market: MarketConfig) -> MarketConfig:
    """``market`` as a backtest or sim charges it.

    Only the built-in crypto entry differs. Live fills carry no slippage cost,
    but the estimate sizes real orders and checks that they can be funded, so
    the entry itself keeps what those use. A market the caller built is
    charged as it says.
    """
    return _SIMULATED_CRYPTO if market is _BUILTIN_MARKETS["crypto"] else market


def load_market_configs() -> dict[str, MarketConfig]:
    """Return the built-in market registry (a copy — callers can't mutate it)."""
    return dict(_BUILTIN_MARKETS)


def get_market(
    market_name: str,
    markets: dict[str, MarketConfig] | None = None,
) -> MarketConfig:
    """Get a single market config by name.

    markets: a pre-built registry to look up in directly, bypassing the
        built-in one entirely. Lets a caller outside this package register
        its own markets (e.g. `get_market("my_market", markets={...})`)
        without touching librae's source.
    """
    resolved = markets if markets is not None else _BUILTIN_MARKETS
    if market_name not in resolved:
        available = list(resolved.keys())
        raise KeyError(f"Market '{market_name}' not found. Available: {available}")
    return resolved[market_name]
