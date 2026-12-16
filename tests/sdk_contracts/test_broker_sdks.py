"""Offline compatibility checks for optional broker SDKs.

These tests import and construct SDK data objects only. They never log in,
open a broker connection, fetch market data, or submit an order.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.sdk_contract


def test_ccxt_contract() -> None:
    from librae.brokers.crypto_adapter import _require_ccxt

    ccxt = _require_ccxt()
    exchange = ccxt.binance()

    assert exchange.id == "binance"
    assert callable(exchange.fetch_ohlcv)
    assert callable(exchange.create_order)
    assert callable(exchange.fetch_orders)
    assert callable(exchange.fetch_order)
    assert callable(exchange.fetch_open_orders)
    assert callable(exchange.cancel_order)


def test_ccxt_standin_matches_ccxt() -> None:
    from librae.brokers.crypto_adapter import _require_ccxt
    from tests.ccxt_standin import PRECISION_MODES, errors

    ccxt = _require_ccxt()

    def lineage(cls: type) -> list[str]:
        return [ancestor.__name__ for ancestor in cls.__mro__]

    standins = vars(errors)
    assert {name: lineage(cls) for name, cls in standins.items()} == {
        name: lineage(getattr(ccxt, name)) for name in standins
    }
    assert {name: getattr(ccxt, name) for name in PRECISION_MODES} == PRECISION_MODES


def test_ccxt_binance_usdm_tiers_carry_the_bracket_fields_the_venue_check_reads() -> None:
    """``CryptoAdapter.verify_venue_setup`` reads Binance's brackets from these fields."""
    from librae.brokers.crypto_adapter import _require_ccxt

    exchange = _require_ccxt().binanceusdm()
    bracket = {
        "bracket": 2,
        "initialLeverage": 100,
        "notionalCap": 600000,
        "notionalFloor": 50000,
        "maintMarginRatio": 0.005,
        "cum": 50.0,
    }
    market = {"id": "BTCUSDT", "symbol": "BTC/USDT:USDT", "quote": "USDT"}

    (tier,) = exchange.parse_market_leverage_tiers(
        {"symbol": "BTCUSDT", "brackets": [bracket]}, market
    )

    assert exchange.has["fetchLeverageTiers"] is True
    assert (
        tier["minNotional"],
        tier["maxNotional"],
        tier["maxLeverage"],
        tier["maintenanceMarginRate"],
        tier["info"]["cum"],
    ) == (50000, 600000, 100, 0.005, 50.0)


def test_ccxt_cancel_in_progress_reads_as_pending() -> None:
    from librae.brokers.crypto_adapter import _require_ccxt
    from librae.live.executor import LiveExecutor

    ccxt = _require_ccxt()

    assert ccxt.binance().parse_order_status("PENDING_CANCEL") == "canceling"
    assert ccxt.htx().parse_order_status("11") == "canceling"
    assert LiveExecutor._normalize_status("canceling") == "cancel_pending"


def test_shioaji_contract() -> None:
    from librae.brokers.shioaji_adapter import _require_shioaji

    sj = _require_shioaji()
    common = {
        "price": 0,
        "quantity": 1,
        "action": sj.Action.Buy,
        "order_type": sj.OrderType.IOC,
    }

    stock_order = sj.StockOrder(
        price_type=sj.StockPriceType.MKT,
        custom_field="ABC123",
        **common,
    )
    futures_order = sj.FuturesOrder(
        price_type=sj.FuturesPriceType.MKT,
        custom_field="ABC123",
        **common,
    )

    assert stock_order.quantity == 1
    assert futures_order.quantity == 1
    assert stock_order.custom_field == "ABC123"
    assert callable(sj.Shioaji.update_status)
    assert callable(sj.Shioaji.list_trades)
    assert callable(sj.Shioaji.cancel_order)
    for method in (
        "subscribe",
        "unsubscribe",
        "set_on_tick_fop_v1_callback",
        "set_event_callback",
        "set_session_down_callback",
    ):
        assert callable(getattr(sj.Shioaji, method))
    for field in ("code", "datetime", "close", "volume", "total_volume", "simtrade"):
        assert hasattr(sj.TickFOPv1, field)
    assert sj.QuoteType("tick") == sj.QuoteType.Tick


def test_shioaji_deal_carries_no_fee() -> None:
    """Why ShioajiAdapter declares its fill reports carry no fees, and the
    shape its tests give a fake deal."""
    from librae.brokers.shioaji_adapter import ShioajiAdapter, _require_shioaji

    sj = _require_shioaji()
    fields = {name for name in dir(sj.Deal) if not name.startswith("_")}

    assert {"seq", "price", "quantity", "ts", "datetime"} <= fields
    assert not fields & {"commission", "fee", "fees", "tax"}
    assert ShioajiAdapter.fill_reports_carry_fees is False
