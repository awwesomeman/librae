"""Unified cost model for backtesting.

Handles commission, slippage, transaction tax, and PnL calculation
for both spot and futures instruments via a single `multiplier` pattern.
multiplier always comes from the per-symbol registry (librae/config/symbols.py) —
auto-1.0 for spot, required-explicit for contract_* instruments. tick_size
comes from symbols.py when overridden there, otherwise from market_config.py's
market-level approximation (see librae/config/symbols.py's module
docstring for why these two have different risk profiles/fallback rules).

Design references:
- Backtrader `cashadjust()`: multiplier unifies spot/futures PnL
- QSTrader `FeeModel`: commission and tax separated
- bt: keep it minimal (< 80 lines)

All parameters are scalars for vectorbt compatibility in future param sweeps.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from math import isfinite
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from librae.config.market_config import MarketConfig
    from librae.core.run_config import RunConfig


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CostModel:
    """Immutable cost/PnL model for a single instrument.

    Costs and the multiplier only: margin belongs to the instrument
    (``librae.core.margin.MarginSpec``).

    Attributes:
        multiplier: Contract multiplier. Spot=1.0, futures=tick_value/tick_size.
        commission_rate: Per-side rate on notional (e.g. 0.001 = 10 bps).
        min_commission: Per-side minimum commission per trade.
        commission_per_contract: Per-side fixed fee per unit of quantity
            (per contract for futures). See calc_commission for how the three
            commission fields combine.
        slippage_ticks: Number of ticks slippage per side.
        slippage_rate: Per-side slippage as a rate on notional (e.g. 0.0005 =
            5 bps), added to the slippage_ticks part.
        tick_size: Minimum price increment.
        tax_rate: Per-side tax rate (e.g. 0.00002 for TW futures). Applied symmetrically on both buy and sell.
        volume_impact_ticks: Extra slippage_ticks-equivalent at 100% participation
            of the execution policy's causal reference volume, scaled linearly
            down to 0 at 0% participation.
            0 (default) disables market impact entirely.
    """

    multiplier: float
    commission_rate: float
    min_commission: float
    slippage_ticks: float
    tick_size: float
    tax_rate: float
    volume_impact_ticks: float = 0.0
    commission_per_contract: float = 0.0
    slippage_rate: float = 0.0

    def __post_init__(self) -> None:
        if not all(isfinite(value) for value in asdict(self).values()):
            raise ValueError("CostModel values must be finite")
        if self.multiplier <= 0:
            raise ValueError("multiplier must be positive")
        if self.tick_size <= 0:
            raise ValueError("tick_size must be positive")
        for name in (
            "commission_rate",
            "min_commission",
            "commission_per_contract",
            "slippage_ticks",
            "slippage_rate",
            "tax_rate",
            "volume_impact_ticks",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be non-negative")

    @classmethod
    def zero(cls) -> CostModel:
        """Zero-cost model for research or testing."""
        return cls(
            multiplier=1.0,
            commission_rate=0.0,
            min_commission=0.0,
            slippage_ticks=0.0,
            tick_size=0.01,
            tax_rate=0.0,
            volume_impact_ticks=0.0,
            commission_per_contract=0.0,
            slippage_rate=0.0,
        )

    @classmethod
    def from_config(
        cls,
        config: RunConfig,
        symbol: str | None = None,
        override: CostModel | None = None,
        markets: dict[str, MarketConfig] | None = None,
    ) -> CostModel:
        """Resolve cost model for one symbol, with standard priority:
        explicit override > config.symbol_cost_overrides[symbol] > config.cost_overrides
        (run-wide fallback) > the built-in symbol registry's per-symbol
        multiplier (spot auto-1.0, contract_* required-explicit),
        tick_size (optional override) and commission_per_contract, taken from
        the symbol's product when it names one (default_commission_per_contract)
        > market-level defaults for everything else (see
        librae/config/symbols.py's module docstring).

        An override of slippage_ticks or slippage_rate replaces the market's
        whole default slippage, whichever of the two the market uses. The
        built-in crypto default differs by config.mode (simulated_market).

        symbol: which symbol to resolve for — defaults to config.symbol
            (symbols[0]). Pass explicitly to resolve a different symbol in
            a multi-asset run, e.g. one with a different contract
            multiplier (TXFR1=200 vs MXFR1=50, same tw_futures market).

        markets: pre-built registry passed through to get_market() —
            lets a caller resolve config.market against markets it built
            itself instead of librae's built-in market registry.

        Raises:
            ValueError: `symbol` isn't in the built-in registry (so no
                multiplier can be resolved at all — not even the spot
                auto-default, since we don't know the instrument_type) and
                neither config.symbol_cost_overrides[symbol] nor config.cost_overrides
                supplies multiplier either; or it is a tw_futures symbol
                with no product and no commission_per_contract override.
        """
        if override is not None:
            return override
        fields, _ = _resolve_cost_fields(
            config, symbol if symbol is not None else config.symbol, markets
        )
        return cls(**fields)

    @classmethod
    def from_market(
        cls,
        market: MarketConfig,
        *,
        multiplier: float,
        tick_size: float | None = None,
        commission_per_contract: float = 0.0,
    ) -> CostModel:
        """Build CostModel from MarketConfig (librae/config/market_config.py) + a per-symbol
        multiplier (required — see librae/config/symbols.py). tick_size
        defaults to the market's approximate value when not overridden.
        commission_per_contract is per-product only: products in one market
        are charged different per-contract fees."""
        return cls(
            multiplier=multiplier,
            commission_rate=market.commission_rate,
            min_commission=market.min_commission,
            slippage_ticks=float(market.slippage_ticks),
            tick_size=tick_size if tick_size is not None else market.tick_size,
            tax_rate=market.tax_rate,
            volume_impact_ticks=market.volume_impact_ticks,
            commission_per_contract=commission_per_contract,
            slippage_rate=market.slippage_rate,
        )

    def calc_pnl(self, entry_price: float, exit_price: float, quantity: float) -> float:
        """Gross PnL for a round-trip trade.

        Spot:    (exit - entry) * quantity * 1.0
        Futures: (exit - entry) * quantity * (tick_value / tick_size)
        """
        return (exit_price - entry_price) * quantity * self.multiplier

    def calc_commission(self, price: float, quantity: float) -> float:
        """Single-side commission.

        max(|quantity| * commission_per_contract + |notional| * commission_rate,
            min_commission)

        The per-contract fee and the rate add, and min_commission floors the
        sum for the whole trade: a per-unit fee with a per-trade minimum, as
        in zipline's PerShare, plus the rate term on top.
        """
        notional = price * quantity * self.multiplier
        return max(
            abs(quantity) * self.commission_per_contract + abs(notional) * self.commission_rate,
            self.min_commission,
        )

    def calc_slippage(
        self, price: float, quantity: float, *, bar_volume: float | None = None
    ) -> float:
        """Single-side slippage cost in quote currency.

        |notional| * slippage_rate + |quantity| * multiplier * slippage_ticks * tick_size

        bar_volume (optional): when given together with volume_impact_ticks > 0,
        adds a market-impact component that scales linearly with how much
        of the bar's volume this fill consumes. Omit it when no observed bar
        volume is available; that preserves the flat cost.
        """
        ticks = self.slippage_ticks
        if bar_volume and bar_volume > 0 and self.volume_impact_ticks > 0:
            ticks += self.volume_impact_ticks * (abs(quantity) / bar_volume)
        per_unit = abs(price) * self.slippage_rate + ticks * self.tick_size
        return per_unit * abs(quantity) * self.multiplier

    def calc_tax(self, price: float, quantity: float) -> float:
        """Per-side transaction tax. Applied symmetrically on both buy and sell."""
        if self.tax_rate <= 0:
            return 0.0
        notional = price * quantity * self.multiplier
        return abs(notional) * self.tax_rate

    def total_cost(
        self,
        price: float,
        quantity: float,
        *,
        bar_volume: float | None = None,
    ) -> float:
        """Total single-side cost: commission + slippage + tax."""
        return (
            self.calc_commission(price, quantity)
            + self.calc_slippage(price, quantity, bar_volume=bar_volume)
            + self.calc_tax(price, quantity)
        )


def market_default_cost_fields(
    config: RunConfig,
    symbol: str | None = None,
    markets: dict[str, MarketConfig] | None = None,
) -> frozenset[str]:
    """The CostModel fields ``CostModel.from_config`` takes from market-level defaults.

    Empty when the symbol's overrides, registry entry or product set every
    field; any name here means the symbol's fills are priced partly by an
    approximation shared by its whole market.
    """
    _, defaulted = _resolve_cost_fields(
        config, symbol if symbol is not None else config.symbol, markets
    )
    return defaulted


def _resolve_cost_fields(
    config: RunConfig,
    symbol: str,
    markets: dict[str, MarketConfig] | None = None,
) -> tuple[dict[str, object], frozenset[str]]:
    """CostModel fields for one symbol in from_config's priority, and the
    names among them whose value is the market-level default."""
    from librae.config.market_config import get_market, simulated_market
    from librae.config.symbols import (
        declared_specs,
        default_commission_per_contract,
        product_of,
    )

    route = (config.instrument_overrides or {}).get(symbol, {})
    specs = declared_specs(symbol, route)
    if specs is not None:
        multiplier, tick_size = specs.multiplier, specs.tick_size
        symbol_market = specs.market
    else:
        multiplier, tick_size = None, None
        symbol_market = config.market
    symbol_market = route.get("market", symbol_market)
    mc = get_market(symbol_market, markets=markets)
    if config.mode != "live":
        mc = simulated_market(mc)

    # symbol_cost_overrides[symbol] wins over the run-wide cost_overrides
    # fallback for anything both specify.
    overrides = dict(config.cost_overrides or {})
    overrides.update((config.symbol_cost_overrides or {}).get(symbol, {}))

    multiplier = overrides.get("multiplier", multiplier)
    tick_size = overrides.get("tick_size", tick_size)
    if multiplier is None:
        raise ValueError(
            f"No multiplier for symbol={symbol!r} — pass config.symbol_cost_overrides={{"
            f"{symbol!r}: {{'multiplier': ...}}}} (or config.cost_overrides for a "
            "single-symbol run), or name its product in "
            "instrument_overrides[symbol]['product'] (spot instruments default to "
            "1.0 automatically; contract_* instruments need it explicit)."
        )
    handed = {"multiplier": multiplier, "tick_size": tick_size}
    fields = asdict(CostModel.from_market(mc, **handed))
    # from_market fills from the market whatever it was not handed.
    defaulted = {name for name in fields if handed.get(name) is None and name not in overrides}
    if "commission_per_contract" not in overrides:
        # Per-contract commission is per product; without a product it is the
        # market's rate-only default (or refused, for tw_futures).
        product = product_of(symbol, route)
        fields["commission_per_contract"] = default_commission_per_contract(
            symbol, symbol_market, product
        )
        if product is not None:
            defaulted.discard("commission_per_contract")
    slippage = {"slippage_ticks", "slippage_rate"}
    if slippage & overrides.keys():
        # The caller's slippage is all of it: the market's default may be in
        # the other unit, and the two add.
        fields.update(dict.fromkeys(slippage, 0.0))
        defaulted -= slippage
    fields.update(overrides)
    return fields, frozenset(defaulted)
