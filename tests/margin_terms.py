"""Margin specs for tests that call the executor directly."""

from __future__ import annotations

from collections.abc import Callable

from librae.core.margin import MarginSpec


def rate_margin(initial: float = 1.0, maintenance: float = 0.0) -> MarginSpec:
    """A constant rate-basis spec, as ``instrument_overrides[symbol]['margin']`` declares one."""
    return MarginSpec.declared({"basis": "rate", "initial": initial, "maintenance": maintenance})


# Initial margin at full notional and no maintenance: a contract held unlevered,
# and a spot short backed by its whole value.
FULL_MARGIN = rate_margin()


def margin_of(spec: MarginSpec | None = FULL_MARGIN) -> Callable[[str], MarginSpec | None]:
    """A ``get_margin`` giving every symbol ``spec``."""
    return lambda _symbol: spec


def bracket(cap: float, leverage: float, rate: float, amount: float) -> dict[str, float]:
    """One declared notional bracket."""
    return {
        "notional_cap": cap,
        "max_leverage": leverage,
        "maintenance": rate,
        "maintenance_amount": amount,
    }


# Notional brackets shaped like Binance's BTCUSDT table. The third and fourth
# carry the rates and amounts of Binance's worked examples (1% less 1,300 and
# 2.5% less 16,300); the other figures are illustrative, each amount the one
# that keeps maintenance continuous at its floor.
BTC_BRACKETS: dict[str, object] = {
    "basis": "rate",
    "brackets": [
        bracket(50_000, 125, 0.004, 0),
        bracket(250_000, 100, 0.005, 50),
        bracket(1_000_000, 50, 0.01, 1_300),
        bracket(10_000_000, 20, 0.025, 16_300),
        bracket(20_000_000, 10, 0.05, 266_300),
        bracket(50_000_000, 5, 0.10, 1_266_300),
        bracket(100_000_000, 4, 0.125, 2_516_300),
        bracket(200_000_000, 3, 0.15, 5_016_300),
        bracket(300_000_000, 2, 0.25, 25_016_300),
        bracket(500_000_000, 1, 0.5, 100_016_300),
    ],
}
