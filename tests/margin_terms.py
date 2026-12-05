"""Margin specs for tests that call the executor directly."""

from __future__ import annotations

from collections.abc import Callable

from librae.core.margin import MarginSpec


def rate_margin(
    initial: float = 1.0,
    maintenance: float = 0.0,
    *,
    max_notional: float | None = None,
) -> MarginSpec:
    """A constant rate-basis spec, as ``instrument_overrides[symbol]['margin']`` declares one."""
    declared: dict[str, object] = {
        "basis": "rate",
        "initial": initial,
        "maintenance": maintenance,
    }
    if max_notional is not None:
        declared["max_notional"] = max_notional
    return MarginSpec.declared(declared)


# Initial margin at full notional and no maintenance: a contract held unlevered,
# and a spot short backed by its whole value.
FULL_MARGIN = rate_margin()


def margin_of(spec: MarginSpec | None = FULL_MARGIN) -> Callable[[str], MarginSpec | None]:
    """A ``get_margin`` giving every symbol ``spec``."""
    return lambda _symbol: spec
